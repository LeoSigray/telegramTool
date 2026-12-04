"""
api/miniapp_parse.py — умный парсинг под канал или нишу покупателя, по человеку на нажатие.

Поиск не идёт сам по себе: его запускает нажатие большой кнопки. Нажал — умный парсинг
(parsing/smart) ищет подходящих людей именно под канал, продукт или нишу этого покупателя.
Люди отдаются по мере нахождения: как только человек прошёл все проверки, он сразу попадает в
список клиентов и ему уходит сообщение (api/miniapp_send.py), не дожидаясь конца поиска. Нажал
несколько раз подряд — один поиск ищет столько людей, сколько нажатий ждёт (до MAX_BATCH).
Общая база контактов (Excel) не используется.

Парсинг идёт внутри сервиса на клиенте из пула (отдельный процесс упирался бы в те же файлы
сессий: database is locked), по одному поиску за раз. Прошлые поиски не пропадают: профиль
покупателя, прочитанные чаты и «зёрна» лежат в базе парсера, поэтому следующий поиск быстрее.

Telegram ограничивает, сколько @имён аккаунт может открыть за сутки (ResolveUsername). Когда
аккаунт упирается в этот лимит, он помечается и поиск переходит на другой аккаунт.
"""
import asyncio
import logging
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime

from telethon.errors import FloodWaitError, FrozenMethodInvalidError
from telethon.tl.functions.contacts import ResolveUsernameRequest

from data import analytics as an
from data import miniapp_store as store
from optimizer import health
from parsing.smart.run import ChannelProfileUnavailable, run_smart_parse
from parsing.smart.settings import OUT_DIR, Params
from .client_pool import pool
from .miniapp_features import search_flow
from .miniapp_sources import SourcePass, collect as collect_sources, fresh_enough

log = logging.getLogger(__name__)

MAX_MINUTES = float(os.getenv("MINIAPP_PARSE_MINUTES", "15") or 15)  # старый поиск по нажатию
SEARCH_MINUTES = float(os.getenv("MINIAPP_SEARCH_MINUTES", "60") or 60)  # прежние задачи с разделённым бюджетом
SEARCH_WINDOW_SECONDS = 3 * 60 * 60  # Один срок для всех типов нового запуска радара.
DAYS = int(os.getenv("MINIAPP_PARSE_DAYS", "30") or 30)              # окно свежести сообщений
MAX_BATCH = 5                   # сколько людей ищем за один поиск, если нажали несколько раз подряд
RESERVE = 10                    # запасные кандидаты: если лучший уже найден раньше, берём следующего
# Прогрев: сколько людей искать заранее, до первого нажатия. Первый поиск по новому
# каналу длится минуты (профиль, чаты, чтение), и ждать их у спиннера покупатель не будет.
# Зато между вводом канала и первым нажатием он читает и правит текст рассылки — вот в это
# время человек и ищется. К нажатию он уже готов, и поиск не запускается вовсе.
PREWARM = int(os.getenv("MINIAPP_PREWARM", "2") or 2)
PREWARM_RETRY_SEC = float(os.getenv("MINIAPP_PREWARM_RETRY", "900") or 900)
ACCOUNT_TRIES = 3               # предел числа аккаунтов за один проход
IDLE_SEC = 3.0
PEOPLE_PASS_PAUSE_SEC = 15      # Пауза между раундами поиска, не ограничение Telegram.
# По одному заданию на тип — два поиска людей не пишут один профиль одновременно.
_SEARCH_KINDS = {"people", "groups", "channels"}
_busy_clients: set[str] = set()
_FLOOD_RE = re.compile(r"FloodWait (\d+) с")


def _flooded_until(name: str) -> float:
    raw = store.state_get(f"parse_flood:{name}")
    try:
        return float(raw or 0)
    except ValueError:
        return 0.0


def _mark_flood(name: str, seconds: int) -> None:
    store.state_set(f"parse_flood:{name}", str(time.time() + seconds))
    log.warning("[miniapp-parse] %s: Telegram ограничил поиск на %d мин, берём другой аккаунт", name, seconds // 60)


def _available_clients(exclude: set[str]) -> list[str]:
    now = time.time()
    return [name for name in pool.list_active() if name not in exclude and name not in _busy_clients
            and not store.state_get(f"parse_frozen:{name}")
            and health.is_available(name) and _flooded_until(name) < now]


def _client(exclude: set[str]):
    """Приоритет заданному аккаунту, если он доступен; иначе — давно не использованному."""
    names = _available_clients(exclude)
    if not names:
        return None
    want = os.getenv("MINIAPP_PARSE_ACCOUNT", "").strip()
    name = want if want in names else min(names, key=lambda n: (
        float(store.state_get(f"parse_used:{n}") or 0), an.sends_last_hours(n, 24), n))
    return name, pool.clients[name]


@contextmanager
def _lease_client(exclude: set[str]):
    # Выбор и фиксация без await: другая задача того же воркера не заберёт аккаунт.
    picked = _client(exclude)
    if picked is None:
        yield None
        return
    name, _ = picked
    _busy_clients.add(name)
    try:
        store.state_set(f"parse_used:{name}", str(time.time()))
        yield picked
    finally:
        _busy_clients.discard(name)


def _params(user: dict, people: int = 1) -> Params:
    """Поиск людей под этого покупателя: его канал или его ниша, а не канал по умолчанию."""
    kind, value, tg = user.get("channel_kind") or "channel", user["channel"], user["tg_id"]
    common = dict(people=people, reserve=RESERVE, days=DAYS, max_minutes=MAX_MINUTES, brief_is_text=True,
                  rebuild_profile=int(user.get("parse_runs") or 0) == 0)   # первый поиск строит профиль заново
    if kind == "topic":
        # канала нет: условное имя для профиля и истории, а суть берётся из слов покупателя
        params = Params(channel=f"topic-{tg}", topic=value, brief=value, **common)
    else:
        params = Params(channel=value, **common)
    params.out = os.path.join(OUT_DIR, f"{params.channel}_{datetime.now():%Y%m%d-%H%M%S}.xlsx")
    return params


def _lead_evidence(candidate) -> dict:
    msg = candidate.msg
    source = getattr(candidate, "source", None)
    active = getattr(candidate, "chats_active", 0)
    members = getattr(candidate, "chats_member", 0)
    request = getattr(candidate, "kind", "") == "hot" and bool(getattr(msg, "msg_id", 0))
    evidence: dict = {"kind": "request" if request else "activity"}
    details = getattr(candidate, "communities", None)
    if details is not None:
        evidence["communities"] = details
        evidence["communities_unavailable"] = getattr(candidate, "communities_unavailable", 0)
        evidence["target_communities"] = len(details) + evidence["communities_unavailable"]
    confirmed = getattr(candidate, "confirmed_memberships", 0)
    if confirmed:
        evidence["confirmed_memberships"] = confirmed
    if active:
        evidence["active_chats"] = active
    if members:
        evidence["member_chats"] = members
    # Из закрытых источников показываем только сигнал, без текста, имени и ссылки.
    public = re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", getattr(source, "username", "") or "")
    communities = getattr(candidate, "target_communities", 0) or (1 if source else 0)
    if details is None and not request and communities:
        evidence["target_communities"] = communities
        if communities == 1 and public:
            evidence["source"] = (source.title or source.username)[:100]
            evidence["source_url"] = source.link()
    if request and getattr(msg, "text", "") and public:
        evidence["quote"] = msg.text.strip()
        evidence["source"] = (source.title or source.username)[:100]
        evidence["url"] = msg.link(source)
        if msg.date:
            evidence["at"] = msg.date.isoformat()
    return evidence


def _to_leads(people: list, *, with_description: bool = False) -> list[dict]:
    out = []
    for c in people:
        au = getattr(c, "author", None)
        if not au or not au.username:
            continue
        quote = " ".join((c.msg.text or "").split())[:200] if getattr(c.msg, "msg_id", 0) else ""
        lead = {"username": au.username, "user_id": c.msg.sender_id, "name": au.name,
                "tier": getattr(c, "tier", "C"), "interest": getattr(c, "interest", 0.0),
                "why": quote or getattr(c, "why", ""), "evidence": _lead_evidence(c)}
        if with_description:
            lead["description"] = (getattr(au, "about", None) or "").strip()[:1024]
        out.append(lead)
    return out


def _flood_seconds(log_path: str) -> int:
    """Самое долгое ожидание, которое Telegram потребовал за поиск (по журналу парсера)."""
    try:
        with open(log_path, encoding="utf-8") as f:
            return max((int(x) for x in _FLOOD_RE.findall(f.read())), default=0)
    except OSError:
        return 0


def _take(tg: int, people: list, need: int, got: int) -> int:
    """Новые люди из найденных: кого ещё не находили, не писали и не просили не беспокоить.
    Сразу кладёт их в список клиентов, чтобы сообщение ушло, не дожидаясь конца поиска. Возвращает, сколько взято."""
    leads = _to_leads(people)
    known = store.known_leads(tg)
    contacted = an.already_contacted([ld["username"].lower() for ld in leads]) if leads else set()
    fresh = []
    for ld in leads:
        uname = ld["username"].lower()
        if len(fresh) + got >= need:
            break
        if uname not in known and uname not in contacted and not an.is_suppressed(uname):
            fresh.append(ld)
            known.add(uname)
    taken = store.add_leads(tg, fresh)
    for ld in fresh:
        log.info("[miniapp-parse] нашли @%s (покупатель %s)", ld["username"].lower(), tg)
    return taken


def _people_read_days(filters: dict) -> int:
    # Старый клиент отправлял days=1 для «Любая». Сервер не должен сужать это окно.
    hours = filters.get("freshness_hours")
    if hours is None:
        return filters.get("days", DAYS)
    return (hours + 23) // 24 if hours else DAYS


async def find_people(user: dict, need: int, *, search: dict | None = None, items: dict | None = None) -> int:
    """Ищет need новых людей для покупателя. Каждый найденный сразу попадает в его список клиентов
    (по мере нахождения, а не в конце). Возвращает, сколько нашли."""
    tg = user["tg_id"]
    tried: set[str] = set()
    got = len(items) if items is not None else 0
    if search is None and got >= need:
        return got
    completed = False
    profile_error = None
    for _ in range(ACCOUNT_TRIES):
        with _lease_client(tried) as picked:
            if picked is None:
                log.warning("[miniapp-parse] нет свободного аккаунта для поиска (покупатель %s)", tg)
                break
            name, client = picked
            tried.add(name)
            # Дешёвая проверка аккаунта перед поиском. Эталон — официальный @telegram: он
            # существует всегда, поэтому «нет такого имени» означает не мёртвое имя, а
            # ослепший аккаунт. Такой отдаёт «No user has X as username» про любое имя, и
            # поиск завершается «успешно» с нулём людей: на прогоне по окнам так отпали все
            # 42 найденных канала, включая живые @itokna и @satels_okna. Проверять канал
            # покупателя для этого нельзя — его может не существовать по-настоящему.
            try:
                await client(ResolveUsernameRequest("telegram"))
            except FloodWaitError as e:
                _mark_flood(name, e.seconds)
                continue
            except Exception as e:  # noqa: BLE001
                log.warning("[miniapp-parse] %s не видит даже @telegram (%s) — аккаунт ослеп, "
                            "отправляем отдыхать и берём другой", name, type(e).__name__)
                try:
                    health.on_error(name, "resolve_blocked")
                except Exception:  # noqa: BLE001 — не смогли записать, но искать на нём всё равно нельзя
                    pass
                continue                      # name уже в tried: следующий заход возьмёт другой аккаунт

            params = _params(user, need if search else need - got)
            if search:
                filters = search["filters"]
                params.goal = filters.get("goal", "")
                params.profile_scope = str(tg) if params.goal else ""
                parts = (params.brief, filters["brief"], filters["keywords"])
                params.brief = "\n".join(part for part in dict.fromkeys(parts) if part)
                params.max_minutes = _people_remaining_seconds(search) / 60
                params.days = _people_read_days(filters)
                params.prioritize_saved_sources = True
                params.discovery_first = filters.get("_policy", {}).get("name") == "expanded"
                params.radar_continuous = True
                params.radar_keywords = tuple(dict.fromkeys(
                    q.strip()[:100] for q in re.split(r"[,;\n·]+", filters["keywords"]) if q.strip()))[:5]
                params.min_confirmed_memberships = filters.get("min_chats", 0)
                params.languages = filters["language"]
                if _people_mode(filters) == "requests":
                    params.warm = False
                params.out = os.path.join(OUT_DIR, f"mini-search-{search['id']}.xlsx")

            def on_found(people: list) -> None:
                nonlocal got
                if search is None:
                    got += _take(tg, people, need, got)
                elif search["kind"] == "people":
                    before = len(items)
                    _collect_people(people, search, items, None)
                    got = len(items)
                    if got > before:
                        store.publish_search_people(search["id"], list(items.values()))

            log.info("[miniapp-parse] ищем %d чел.: %s %r через %s (покупатель %s)",
                     need - got, user.get("channel_kind"), params.topic or params.channel, name, tg)
            try:
                await run_smart_parse(params, client=client, echo=False, on_found=on_found,
                                      on_people=on_found if search is None else None,
                                      handle_signals=False)
                completed = True
            except asyncio.CancelledError:
                raise
            except ChannelProfileUnavailable as error:
                profile_error = error
                log.warning("[miniapp-parse] %s не смог открыть @%s для профиля, пробуем следующий клиент",
                            name, params.channel)
                continue
            except FloodWaitError as error:
                _mark_flood(name, error.seconds)
                continue
            except Exception:  # noqa: BLE001
                log.exception("[miniapp-parse] поиск не удался (покупатель %s)", tg)
                if search and not items:
                    raise
            flood = _flood_seconds(os.path.splitext(params.out)[0] + ".log")
            if flood > params.max_flood_wait:
                _mark_flood(name, flood)
            if got >= need or flood <= params.max_flood_wait:
                return got               # нашли всех или поиск прошёл целиком: новых людей больше нет
    if search and not completed and not items:
        if profile_error:
            raise profile_error
        raise RuntimeError("Нет доступного клиента для поиска")
    return got


def _people_mode(filters: dict) -> str:
    return filters.get("people_mode") or ("requests" if filters.get("requests_only") else "mixed")


def _collect_people(people: list, search: dict, items: dict, limit: int | None) -> None:
    filters = search["filters"]
    mode = _people_mode(filters)
    matched = [person for person in people if
               (person.kind != "hot" or fresh_enough(person.msg.date, filters.get("freshness_hours", 0))) and
               (mode != "requests" or person.kind == "hot") and
               (mode != "audience" or person.kind != "hot") and
               (person.kind == "hot" or getattr(person, "confirmed_memberships", 0) >= filters.get("min_chats", 0))]
    if len(matched) != len(people):
        log.info("[miniapp-parse] поиск %s: фильтры людей отсеяли %s из %s", search["id"], len(people)-len(matched), len(people))
    leads = _to_leads(matched, with_description=True)
    contacted = an.already_contacted([lead["username"].lower() for lead in leads]) if leads else set()
    for lead in leads:
        if limit is not None and len(items) >= limit:
            break
        username = lead["username"].lower()
        if username in contacted or an.is_suppressed(username):
            continue
        items.setdefault(username, {**lead, "username": username})


def group_defaults(user):
    from parsing.smart.profile import Profile

    params = _params(user)
    try:
        profile = Profile.load(params.profile_path())
        if params.topic and profile.brief != params.topic:
            profile = None
    except (OSError, ValueError, TypeError):
        profile = None
    city = (profile.geo if profile else "") or (
        params.topic.rsplit("·", 1)[1].strip() if params.topic and "·" in params.topic else "")
    phrases = []
    for term in (profile.topic_terms[:5] if profile else []):
        if len(", ".join([*phrases, term])) <= 160:
            phrases.append(term)
    return {"keywords": ", ".join(phrases), "city": city[:80]}


async def _find_sources(user, search, items):
    from parsing.smart.profile import Profile
    from parsing.smart.runlog import RunLog
    from parsing.smart.store import Store
    from parsing.smart.youtube import YouTubeFinder

    params = _params(user)
    cfg = dict(search["filters"])
    params.goal = cfg.get("goal", "")
    params.profile_scope = str(user["tg_id"]) if params.goal else ""
    params.languages = cfg.get("language", "ru")
    profile = Profile.load(params.profile_path()) if os.path.isfile(params.profile_path()) else None
    if profile and not cfg.get("keywords") and profile.topic_terms:
        cfg["keywords"] = ", ".join(profile.topic_terms[:5])
    if search["kind"] == "groups":
        defaults = {"keywords": "", "city": ""} if params.goal else group_defaults(user)
        cfg["keywords"] = search["filters"].get("keywords") or defaults["keywords"]
        if not cfg.get("city") and not cfg.get("global_groups"):
            cfg["city"] = defaults["city"]
    search = {**search, "filters": cfg}
    log_path = os.path.join(OUT_DIR, f"mini-search-{search['id']}.log")
    run_log = RunLog(log_path, echo=False)
    source_store = None
    tried = set()
    progress = SourcePass(len(items) if search.get('deadline_at') is not None else 0)

    async def youtube(queries):
        nonlocal source_store
        if source_store is None:
            source_store = Store(params.db_path)
        finder = YouTubeFinder(source_store, params, run_log)
        result = await finder.run(queries)
        if finder.blocked and not result:
            raise OSError("YouTube недоступен")
        return result

    try:
        for _ in range(ACCOUNT_TRIES):
            with _lease_client(tried) as picked:
                if picked is None:
                    break
                name, client = picked
                tried.add(name)
                try:
                    return await collect_sources(client, search, items, youtube, progress=progress,
                        on_found=lambda: store.publish_search_results(search['id'], list(items.values())))
                except FrozenMethodInvalidError:
                    # Отдельный карантин поиска, а не удаление сессии из общего пула.
                    store.state_set(f"parse_frozen:{name}", str(time.time()))
                    log.warning("[miniapp-parse] поиск %s (%s): аккаунт %s в карантине поиска (FrozenMethodInvalidError)",
                                search['id'], search['kind'], name)
                except FloodWaitError as error:
                    _mark_flood(name, error.seconds)
        if not items:
            raise RuntimeError("Нет доступного аккаунта для поиска источников")
    finally:
        # YouTube не использует Telegram, поэтому сохраняется при смене аренды.
        try:
            await progress.close()
        finally:
            if source_store is not None:
                source_store.close()
            run_log.close()


def _search_minutes(search: dict) -> float:
    # Общий бюджет делится между выбранными типами, очередь в него не входит.
    return SEARCH_MINUTES / search["filters"].get("budget_parts", 1)


def _people_remaining_seconds(search: dict) -> float:
    if search.get('deadline_at') is not None:
        return store.search_window_remaining(search)
    remaining = search.get("remaining_seconds")
    return _search_minutes(search) * 60 if remaining is None else remaining


async def _find_people_pass(user: dict, search: dict, items: dict) -> None:
    try:
        await find_people(user, MAX_BATCH, search=search, items=items)
    except ChannelProfileUnavailable:
        brief = search["filters"]["brief"].strip()
        if user["channel_kind"] != "channel" or not brief:
            raise
        log.info("[miniapp-parse] поиск %s: используем описание канала для профиля ниши", search['id'])
        await find_people({**user, "channel_kind": "topic", "channel": brief}, MAX_BATCH, search=search, items=items)


async def _run_people_slice(user: dict, search: dict, items: dict) -> None:
    search_id = search["id"]
    remaining = _people_remaining_seconds(search)
    loop = asyncio.get_running_loop()
    start = loop.time()
    try:
        async with asyncio.timeout(remaining):
            await _find_people_pass(user, search, items)
    except asyncio.CancelledError:
        # При остановке воркера сохраняем остаток; отменённую пользователем строку UPDATE не тронет.
        store.requeue_people_search(search_id, max(0, remaining - (loop.time() - start)), pause=0)
        raise
    else:
        # Передаём ход после полного прохода, а не посреди проверки кандидатов.
        log.info("[miniapp-parse] поиск %s: проход закончен, сохранено %s; в очередь", search_id, len(items))
        store.requeue_people_search(search_id, max(0, remaining - (loop.time() - start)), pause=PEOPLE_PASS_PAUSE_SEC)


async def _run_window_slice(user: dict, search: dict, items: dict) -> None:
    left = store.search_window_remaining(search)
    if left <= 0:
        store.finish_search(search['id'], list(items.values()))
        return
    window = asyncio.timeout(left)
    stats = None
    try:
        async with window:
            if search['kind'] == 'people':
                await _find_people_pass(user, search, items)
            else:
                found = await _find_sources(user, search, items)
                if search['kind'] == 'groups' and isinstance(found, dict):
                    stats = found
    except asyncio.CancelledError:
        # Для рестарта сохраняем дедлайн; пользовательская отмена уже записана в БД.
        store.requeue_window_search(search, pause=0)
        raise
    except TimeoutError:
        if window.expired():
            store.finish_search(search['id'], list(items.values()), stats=stats)
            return
        log.warning('[miniapp-parse] поиск %s: тайм-аут прохода, повторим', search['id'])
    except Exception:
        log.exception('[miniapp-parse] поиск %s: сбой прохода, повторим до дедлайна', search['id'])
    store.publish_search_results(search['id'], list(items.values()))
    # Даём аккаунту и очереди паузу, но не заканчиваем поиск при пустом проходе.
    store.requeue_window_search(search, pause=PEOPLE_PASS_PAUSE_SEC, stats=stats)


async def _run_search(search: dict) -> None:
    # После восстановления продолжаем тот же список: ключи и отзывы не исчезают.
    items = {}
    for item in search.get("items", []):
        key = (item.get("username", "") if search["kind"] == "people"
               else item.get("url", "").removeprefix("https://t.me/").rstrip("/"))
        if key:
            items[key.casefold()] = item
    user = {"tg_id": search["tg_id"], "channel": search["project"], "channel_kind": search["project_kind"]}
    try:
        if search.get('deadline_at') is not None:
            await _run_window_slice(user, search, items)
            return
        if search["kind"] == "people":
            await _run_people_slice(user, search, items)
            return
        async with asyncio.timeout(_search_minutes(search) * 60):
            stats = await _find_sources(user, search, items)
            if search["kind"] == "groups" and isinstance(stats, dict):
                store.finish_search(search["id"], list(items.values()), stats=stats)
            else:
                store.finish_search(search["id"], list(items.values()))
    except TimeoutError:
        log.warning("[miniapp-parse] поиск %s (%s): бюджет исчерпан, сохранено %s",
                    search["id"], search["kind"], len(items))
        store.finish_search(search["id"], list(items.values()))
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("[miniapp-parse] поиск %s завершился с ошибкой", search["id"])
        store.finish_search(search["id"], None)

async def _run_cancelable_search(search: dict) -> None:
    search_id = search["id"]
    if store.search_canceled(search_id):
        return
    policy = store.prepare_search_policy(search)
    log.info("[miniapp-parse] стратегия %s: %s (%s)", search_id, policy['name'], policy['reason'])
    if policy.get('blocked') and search.get('deadline_at') is None:
        log.warning("[miniapp-parse] поиск %s: обе стратегии ниже допустимого качества; цель требует уточнения", search_id)
        store.finish_search(search_id, None)
        return
    # Отмена из HTTP записывается в БД; воркер прерывает свой текущий прогон.
    task = asyncio.create_task(_run_search(search))
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=1)
            if not task.done() and store.search_canceled(search_id):
                return
        await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _prewarm_once() -> bool:
    """Найти человека заранее тому, кто ещё не нажимал. True — что-то делали.

    Идёт тем же воркером, что и обычный поиск, поэтому два поиска никогда не борются
    за один аккаунт из пула. Запускается только в простое: реальные нажатия важнее.
    """
    if PREWARM <= 0:
        return False
    tg = store.next_prewarm(PREWARM)
    if tg is None:
        return False
    # не долбимся в того, кому только что не смогли никого найти
    last = store.state_get(f"prewarm_at:{tg}")
    if last and time.time() - float(last) < PREWARM_RETRY_SEC:
        return False
    store.state_set(f"prewarm_at:{tg}", str(time.time()))
    user = store.get_user(tg)
    if not user:
        return False
    log.info("[miniapp-parse] прогрев: ищем человека заранее (покупатель %s)", tg)
    got = await find_people(user, PREWARM)
    log.info("[miniapp-parse] прогрев: нашли %d (покупатель %s)", got, tg)
    return True


async def _run_parallel_searches() -> None:
    active: dict[asyncio.Task, dict] = {}
    try:
        while True:
            try:
                for task in [task for task in active if task.done()]:
                    search = active.pop(task)
                    error = None if task.cancelled() else task.exception()
                    if error is not None:
                        log.error("[miniapp-parse] сбой задачи %s", search["id"], exc_info=error)
                        store.finish_search(search["id"], None)
                store.finish_cooled_people_searches()
                free_kinds = _SEARCH_KINDS - {search["kind"] for search in active.values()}
                # За один проход не запускаем больше заданий, чем свободных аккаунтов.
                for _ in range(min(len(free_kinds), len(_available_clients(set())))):
                    search = store.claim_search(kinds=free_kinds)
                    if search is None:
                        break
                    free_kinds.remove(search["kind"])
                    active[asyncio.create_task(_run_cancelable_search(search))] = search
                if active:
                    await asyncio.wait(active, timeout=IDLE_SEC, return_when=asyncio.FIRST_COMPLETED)
                else:
                    await _run_legacy_once(prewarm=False)
            except Exception:
                log.exception("[miniapp-parse] сбой очереди поиска")
                await asyncio.sleep(10)
    finally:
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)


async def worker_loop() -> None:
    """Ищет людей для покупателей, у которых нажатий больше, чем найденных людей."""
    stale = store.parse_recover()
    if search_flow():
        store.recover_searches()
        await _run_parallel_searches()
        return
    if stale:
        log.info("[miniapp-parse] прерванных перезапуском поисков: %d (повторятся по нажатию)", stale)
    while True:
        await _run_legacy_once(prewarm=True)


async def _run_legacy_once(*, prewarm: bool) -> None:
    tg = None
    try:
        tg = store.next_search()
        if tg is None:
            if not prewarm or not await _prewarm_once():
                await asyncio.sleep(IDLE_SEC)
            return
        user = store.get_user(tg)
        need = min(store.search_need(tg), MAX_BATCH)
        upto = store.newest_queued_tap(tg)
        store.parse_set(tg, "running")
        got = await find_people(user, need)
        store.parse_set(tg, "done" if got else "failed")
        if got < need:
            _give_up(tg, need - got, upto, "не нашли подходящего человека")
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("[miniapp-parse] сбой поиска")
        if tg is not None:
            store.parse_set(tg, "failed")
            _give_up(tg, 1, None, "поиск не удался")
        await asyncio.sleep(10)


def _give_up(tg: int, count: int, upto: int | None, why: str) -> None:
    """Людей не нашли: столько же нажатий не уйдёт, сообщения возвращаются на баланс."""
    store.fail_waiting(tg, count, why, upto)
