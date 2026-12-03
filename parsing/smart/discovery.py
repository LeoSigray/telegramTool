"""Поиск источников для любого клиента: где сидят его покупатели.

Кандидаты (только публичные чаты и каналы с комментариями):
  0. каталог — чаты, уже пробованные для прошлых клиентов, близкие по теме;
  1. поиск Telegram по названиям: короткие запросы «где общаются покупатели» (роль, бизнес,
     площадка). Telegram ищет по названиям плохо, особенно длинными запросами, поэтому
     кроме исходных запросов идут их отдельные слова;
  2. глобальный поиск ПО СООБЩЕНИЯМ публичных чатов: живые фразы покупателя
     («ищу поставщика …»). Чат, где такие сообщения встречаются, — готовый кандидат.
     Чаты, где состоит сам аккаунт, и личные диалоги в результат не берутся;
  3. похожие каналы к каналу клиента.

Отбор:
  • мусор по названию и ранее признанный мусорным — сразу вон;
  • детальная проверка: описание, размер, есть ли комментарии, публичный ли;
  • проба (probe.py): язык, активность, мусор, плотность запросов по теме;
  • граф: от лучших чатов — каналы, из которых пересылают, ссылки t.me/@ и похожие
    каналы; новые кандидаты проходят тот же отбор (одна ступень).
Очередь чтения сортируется по оценке «запросов по теме в неделю» из пробы.

Канал клиента и его обсуждение источниками не бывают: там уже его клиенты.
Всё только чтение: в чаты не вступаем. Запросы идут с паузами, FloodWait выдерживаем.
"""
from __future__ import annotations

import asyncio
import math
import random
from datetime import datetime, timedelta, timezone

from . import textproc as tp
from .junk import junk_by_title
from .models import Source
from .probe import evaluate as evaluate_probes
from .probe import probe_source
from .relevance import TfIdf, core_terms, cosine, profile_lemmas, profile_vector, topic_score

CATALOG_MIN = 0.35   # минимальная близость темы чата из каталога к клиенту
_GENERIC = {"чат", "chat", "группа", "клуб", "сообщество", "форум", "канал", "оптом", "опт",
            "россия", "москва", "купить", "продажа", "магазин", "цена", "заказ"}
GENERIC_B2B = ["чат предпринимателей", "бизнес чат", "предприниматели", "владельцы бизнеса",
               "селлеры маркетплейсов"]


async def _pause(a: float = 1.0, b: float = 2.5) -> None:
    await asyncio.sleep(random.uniform(a, b))


def source_from_entity(ent) -> Source | None:
    from telethon.tl.types import Channel

    if not isinstance(ent, Channel):
        return None
    if getattr(ent, "megagroup", False) or getattr(ent, "gigagroup", False):
        kind = "group"
    elif getattr(ent, "broadcast", False):
        kind = "channel"
    else:
        return None
    username = ent.username or ""
    if not username:
        for u in getattr(ent, "usernames", None) or []:
            if getattr(u, "active", False):
                username = u.username
                break
    return Source(chat_id=ent.id, title=ent.title or "", username=username, kind=kind,
                  members=getattr(ent, "participants_count", 0) or 0,
                  is_member=not getattr(ent, "left", True))


class _Flood(Exception):
    pass


async def _call(coro_factory, params, log, what: str):
    """Один запрос к Telegram с обработкой FloodWait."""
    from telethon.errors import FloodWaitError

    try:
        return await coro_factory()
    except FloodWaitError as e:
        if e.seconds <= params.max_flood_wait:
            log.warn("источники", f"FloodWait {e.seconds} с на «{what}» — ждём и идём дальше")
            await asyncio.sleep(e.seconds + 1)
            return None
        log.error("источники", f"FloodWait {e.seconds} с на «{what}» — этап поиска остановлен")
        raise _Flood() from e


async def _safe(coro_factory, params, log, what: str):
    """Как _call, но прочие ошибки (приватный чат, неверная ссылка) не роняют поиск."""
    try:
        return await _call(coro_factory, params, log, what)
    except _Flood:
        raise
    except Exception as e:  # noqa: BLE001
        log.info("источники", f"пропуск «{what}»: {str(e)[:120]}")
        return None


# Столько «нет такого имени» подряд — и аккаунт считается ослепшим. Пять: у живого
# аккаунта столько мёртвых имён подряд почти не бывает, а слепой отдаёт их все.
BLIND_AFTER = 5


def _size_score(members: int) -> float:
    return 0.0 if members <= 0 else min(1.0, math.log10(max(members, 1)) / 5.0)



def _words(queries: list, stop: set) -> list:
    """Отдельные значимые слова из запросов, по убыванию частоты."""
    from collections import Counter
    cnt: Counter = Counter()
    for q in queries:
        for w in tp.words(q):
            if len(w) >= 4 and w not in stop and not w.isdigit():
                cnt[w] += 1
    return [w for w, _ in cnt.most_common()]


def build_queries(profile, params) -> list:
    """Полный пул запросов для поиска по названиям, в порядке использования:
    короткие (1–2 слова) запросы профиля → их отдельные слова → длинные → «… чат»."""
    base = list(profile.community_queries) or list(GENERIC_B2B)
    local = bool(getattr(profile, "geo", ""))
    if not local:
        # Для локальной ниши запросы под видео не годятся: из «обзор гидронагнетателей
        # 2026» получаются отдельные слова «обзор» и «урок», а по ним находится что
        # угодно, кроме чата нужного города.
        base += [q for q in profile.search_queries if q not in base]
    out: list = []
    seen: set = set()

    def add(q: str) -> None:
        q = " ".join(q.split())
        if q and len(q) <= 40 and q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)

    short = [q for q in base if len(q.split()) <= 2]
    long_ = [q for q in base if len(q.split()) > 2]
    for q in short:
        add(q)
    if not local:
        for w in _words(base, set(tp.read_lexicon("stopwords")) | _GENERIC):
            add(w)
    else:
        # из географических запросов берём сами названия мест, а не все слова подряд
        for place in ([getattr(profile, "geo", "")] + list(getattr(profile, "geo_terms", []))):
            if place:
                add(place)
    for q in long_:
        add(q)
    for q in short[:15]:
        if "чат" not in q.lower() and "chat" not in q.lower():
            add(f"{q} чат")
    return out


class DiscoveryState:
    """Состояние поиска между раундами: кандидаты, использованные запросы, счётчики."""

    def __init__(self, exclude: set, own_ent=None, geo_terms: list | None = None) -> None:
        self.pool = _Pool(exclude, geo_terms)
        self.own_ent = own_ent
        self.used: set = set()            # использованные запросы (в нижнем регистре)
        self.used_phrases: set = set()    # использованные фразы покупателя
        self.round = 0
        self.checked_total = 0            # сколько кандидатов проверено детально за запуск
        self.queued_total = 0             # сколько источников поставлено в очередь за запуск
        self.stop = False                 # Ctrl+C: закончить текущий шаг и выйти
        # зёрна: chat_id → {"src", "ent", "probe", "score", "depth", "expanded"}
        self.seeds: dict = {}
        self.graph_score: dict = {}       # chat_id → сумма весов связей от разных зёрен
        self.graph_edges: set = set()     # (зерно, цель): одна связь считается один раз
        self.web = None                   # WebFinder: поиск по статьям в интернете
        self.web_by_id: dict = {}         # chat_id → очки «советуют сайты»
        self.web_resolved: set = set()    # usernames из статей, которые уже проверяли
        self.linked_seen: set = set()     # привязанные чаты каналов, уже добавленные в пул
        self.msg_search_off = False       # глобальный поиск по сообщениям бесполезен на этом аккаунте
        self.msg_search_empty = 0         # сколько раундов подряд он не дал ничего
        self.msg_search_ok: bool | None = None   # жив ли глобальный поиск (None — ещё не проверяли)
        self.direct_people: set = set()   # авторы, взятые прямо из находок поиска (без пробы чата)
        self.names_resolved = 0           # сколько @имён резолвили за запуск
        self.names_skipped = 0            # сколько пропустили по кешу (мёртвые)
        self.own_names: set = set()       # имена каналов/чатов самого клиента (узнаём до резолва)
        # Ослепший аккаунт отвечает «No user has X as username» про живые каналы: на прогоне
        # по окнам так отпали все 42 имени, включая @itokna и @satels_okna, которые видят
        # восемь других аккаунтов. Поиск отработал «успешно» и нашёл ноль людей, а покупатель
        # увидел «не нашли подходящего человека» и ушёл. Считаем такие ответы, чтобы отличить
        # мёртвые имена от ослепшего аккаунта.
        self.name_misses = 0              # подряд имён, которых аккаунт «не видит»
        self.blind = False                # аккаунт ослеп: имена отпадают все до единого

    def add_seed(self, src, ent, probe, score: float, depth: int) -> None:
        cur = self.seeds.get(src.chat_id)
        if cur is None or depth < cur["depth"]:
            self.seeds[src.chat_id] = {"src": src, "ent": ent, "probe": probe, "score": score,
                                       "depth": depth, "expanded": cur["expanded"] if cur else False}
        else:
            cur["score"] = max(cur["score"], score)
            cur["ent"] = cur["ent"] or ent
            cur["probe"] = cur["probe"] or probe

    def frontier(self, params) -> list:
        """Нерасширенные зёрна, от которых ещё можно идти по графу."""
        return sorted((z for z in self.seeds.values()
                       if not z["expanded"] and z["depth"] < params.graph_depth),
                      key=lambda z: -z["score"])


async def start_discovery(client, params, own_ids: set, log, geo_terms: list | None = None) -> DiscoveryState:
    from telethon.tl.functions.channels import GetFullChannelRequest

    exclude: set = set(own_ids)
    own_ent = None
    own_names: set = {(params.channel or "").lower()} - {""}
    try:
        own_ent = await client.get_entity(params.channel)
        own_full = await client(GetFullChannelRequest(own_ent))
        exclude.add(own_ent.id)
        if getattr(own_ent, "username", None):
            own_names.add(own_ent.username.lower())
        linked = getattr(own_full.full_chat, "linked_chat_id", None)
        if linked:
            exclude.add(linked)
            # имя чата обсуждения тоже нужно: по нему мы узнаём «это сам клиент» ДО резолва
            for ch in (getattr(own_full, "chats", None) or []):
                if ch.id == linked and getattr(ch, "username", None):
                    own_names.add(ch.username.lower())
    except Exception as e:  # noqa: BLE001
        log.warn("источники", f"не удалось прочитать канал клиента: {str(e)[:120]}")
    state = DiscoveryState(exclude, own_ent, geo_terms)
    state.own_names = own_names
    if geo_terms:
        log.info("источники", f"локальная ниша: берём только чаты с упоминанием места "
                              f"({', '.join(geo_terms[:4])})")
    return state


class _Pool:
    """Все кандидаты запуска: chat_id → (Source, entity)."""

    def __init__(self, exclude: set, geo_terms: list | None = None) -> None:
        self.items: dict = {}
        self.exclude = exclude
        self.seen_usernames: set = set()
        # Локальная ниша: берём только чаты, где место названо прямо в имени или описании.
        # Иначе в пул попадает профильный чат ремесла (@pro_shinomontazha), и клиент из
        # Москвы получает коллегу-мастера вместо соседа-автовладельца.
        self.geo_terms = [t.lower() for t in (geo_terms or []) if t and t.strip()]
        self.geo_rejected = 0

    def _geo_ok(self, s, ent) -> bool:
        if not self.geo_terms:
            return True
        hay = " ".join(str(x or "") for x in
                       (s.title, s.username, getattr(ent, "about", ""), getattr(s, "about", "")))
        # «Автомобилисты Москвы» и «чат Москва» — одно и то же место, поэтому сравниваем
        # по леммам, а не по подстроке: иначе падежи в названиях чатов рубят годные чаты.
        from .textproc import lemmas

        words = set(lemmas(hay))
        low = hay.lower()
        for term in self.geo_terms:
            if term in low:                                   # латиница и имена: moskva, spb
                return True
            if set(lemmas(term)) <= words and set(lemmas(term)):
                return True
        return False

    def add(self, ent, via: str):
        s = source_from_entity(ent)
        if s is None or s.chat_id in self.exclude:
            return None
        if s.chat_id in self.items:
            self.items[s.chat_id][0].add_via(via)
            return None
        if not self._geo_ok(s, ent):
            self.geo_rejected += 1
            return None
        s.add_via(via)
        self.items[s.chat_id] = (s, ent)
        if s.username:
            self.seen_usernames.add(s.username.lower())
        return s


async def _add_linked_chats(client, linked: list, pool: _Pool, params, log,
                            state: DiscoveryState) -> list:
    """Привязанные чаты обсуждения каналов — как самостоятельные источники.

    Канал (а из YouTube приходят почти одни каналы) — это вещание: там пишет автор, а не
    покупатели, поэтому плотность запросов по теме у него почти всегда ноль и зерном он
    не становится. Но у канала с комментариями есть привязанный ЧАТ, и вот в нём сидят
    подписчики и пишут «ищу», «посоветуйте». Раньше его id только записывался в базу и
    служил признаком «комментарии включены», сам чат в пул не попадал — и до людей в нём
    дело не доходило. Теперь попадает и проходит обычную пробу наравне со всеми.
    """
    from telethon.tl.types import Channel

    if not linked:
        return []
    added: list = []
    for s, _ent in linked:
        if state.stop or len(added) >= params.linked_chats_per_round:
            break
        cid = s.linked_chat_id
        if not cid or cid in pool.exclude or cid in pool.items or cid in state.linked_seen:
            continue
        state.linked_seen.add(cid)
        ent = await _safe(lambda: client.get_entity(cid), params, log, f"чат канала {s.label()}")
        await _pause(0.5, 1.0)
        if not isinstance(ent, Channel):
            continue
        new = pool.add(ent, f"чат канала {s.label()}")
        if new is not None:
            new.from_linked = True
            # чат наследует вес канала: он пришёл из того же источника
            w = max(state.web_by_id.get(s.chat_id, 0.0), state.graph_score.get(s.chat_id, 0.0))
            if w:
                state.web_by_id[new.chat_id] = max(state.web_by_id.get(new.chat_id, 0.0), w)
            added.append(new.chat_id)
    if added:
        log.info("источники", f"привязанных чатов каналов добавлено: {len(added)} "
                              "(в них комментарии подписчиков — там и ищем людей)")
    return added


async def _qualify(client, ids: list, pool: _Pool, profile, params, store, lex, log,
                   report: list, budget: dict, state: DiscoveryState, depth: int = 0) -> list:
    """Отбор кандидатов: мусор → предфильтр по названию → детали → проба. Возвращает
    [(Source, entity, Probe)] прошедших."""
    from telethon.tl.functions.channels import GetFullChannelRequest

    items = [pool.items[i] for i in ids]
    alive = []
    for s, ent in items:
        reason = junk_by_title(s, lex) or store.junk_reason(s.chat_id, params.junk_recheck_days)
        if reason:
            if not reason.startswith("мусорная тематика"):
                reason = f"ранее признан мусорным ({reason})"
            s.status, s.reason = "rejected", reason
            report.append(s)
        else:
            alive.append((s, ent))
    if not alive:
        return []

    # предфильтр по названию: детально проверяем не больше check_cap за запуск
    plem = profile_lemmas(profile)
    docs = [tp.lemmas(f"{s.title} {s.username.replace('_', ' ')} {s.about}") for s, _ in alive]
    tfidf = TfIdf(docs + [plem], lex.stopwords)
    pvec = profile_vector(tfidf, profile)
    raw = [cosine(tfidf.vector(d), pvec) for d in docs]
    mx = max(raw) or 1.0
    for (s, _), r in zip(alive, raw):
        bonus = 0.3 if "каталог" in s.found_via else 0.0
        bonus += 0.6 * min(1.0, state.graph_score.get(s.chat_id, 0.0) / 2.0)
        bonus += 0.6 * min(1.0, state.web_by_id.get(s.chat_id, 0.0) / 2.0)
        s.meta_score = 0.7 * (r / mx) + bonus
    alive.sort(key=lambda x: -x[0].meta_score)
    room = max(0, min(params.check_cap - budget["checked"],
                      params.total_check_cap - state.checked_total))
    for s, _ in alive[room:]:
        s.status, s.reason = "rejected", f"не проверен: предел детальной проверки ({params.check_cap} за раунд)"
        report.append(s)
    alive = alive[:room]
    budget["checked"] += len(alive)
    state.checked_total += len(alive)

    checked = []
    linked: list = []          # каналы с привязанным чатом: сам чат добавим в пул отдельно
    try:
        for s, ent in alive:
            full = await _safe(lambda: client(GetFullChannelRequest(ent)), params, log, s.label())
            await _pause(1.0, 2.0)
            if full is None:
                s.status, s.reason = "rejected", "не удалось получить данные"
                report.append(s)
                continue
            fc = full.full_chat
            s.about = getattr(fc, "about", "") or ""
            s.members = getattr(fc, "participants_count", 0) or s.members
            s.linked_chat_id = getattr(fc, "linked_chat_id", 0) or 0
            # привязанный чат канала живёт по своим меркам: он всегда меньше самого канала
            # и обычно без username (попасть в него можно только через канал). Читать его
            # мы вправе — ссылку на него дал сам канал, а не поиск по имени.
            min_members = (params.linked_min_members if s.from_linked else
                           params.min_members_channel if s.kind == "channel" else
                           params.min_members_group)
            store.upsert_source(s)
            reason = junk_by_title(s, lex)
            if reason:
                pass
            elif s.kind == "channel" and not s.linked_chat_id:
                reason = "у канала нет комментариев"
            elif not s.username and not s.from_linked:
                reason = "закрытый чат: читаем только публичные"
            elif s.members and s.members < min_members:
                reason = f"мало участников ({s.members} < {min_members})"
            elif s.members > params.max_members:
                reason = f"слишком большой ({s.members}), обычно флуд"
            if reason:
                s.status, s.reason = "rejected", reason
                report.append(s)
            else:
                checked.append((s, ent))
                linked.append((s, ent))
    except _Flood:
        log.warn("источники", "детальная проверка прервана FloodWait")
        for s, ent in alive:
            if not s.status and all(s is not c[0] for c in checked):
                s.status, s.reason = "rejected", "не проверен (FloodWait)"
                report.append(s)

    # Проба стоит запросов к Telegram, а нужно нам 2–3 человека, не 32 чата. Берём
    # лучших по предварительной оценке: кандидаты уже отранжированы тем, как их нашли
    # (сколько авторов YouTube сослалось, сколько связей в графе), поэтому отсекается
    # хвост, а не сильные. На живом прогоне 32 чата стоили 98 с.
    if len(checked) > params.probe_cap:
        local = bool(getattr(profile, "geo", ""))
        if local:
            # В локальной нише тема не различает кандидатов: чаты одного города все
            # одинаково «про город». Зато различает размер — в Новокузнецке клиент
            # сидит в барахолке на 15 тысяч человек, а не в чате дома на сорок.
            checked.sort(key=lambda se: (-(se[0].members or 0), -(se[0].meta_score or 0)))
        else:
            checked.sort(key=lambda se: -(se[0].meta_score or 0))
        skipped = checked[params.probe_cap:]
        checked = checked[:params.probe_cap]
        for s, _ent in skipped:
            s.status, s.reason = "rejected", f"не пробован: хватило {params.probe_cap} лучших за раунд"
            report.append(s)
        log.info("источники", f"проба: берём {params.probe_cap} лучших из "
                              f"{params.probe_cap + len(skipped)} кандидатов"
                              + (" (по числу участников)" if local else ""))

    # проба: смотрим содержимое. Чаты независимы, поэтому идём пачками —
    # последовательный обход с паузами занимал больше минуты на раунд.
    probes: dict = {}
    psem = asyncio.Semaphore(params.probe_concurrency)
    flood_stop = False

    async def probe_one(s, ent):
        nonlocal flood_stop
        async with psem:
            if state.stop or flood_stop:
                return
            try:
                probes[s.chat_id] = await probe_source(client, s, ent, params, store)
            except Exception as e:  # noqa: BLE001
                from telethon.errors import FloodWaitError
                if isinstance(e, FloodWaitError) and e.seconds > params.max_flood_wait:
                    log.warn("источники", f"FloodWait {e.seconds} с на пробе — остальные без пробы")
                    flood_stop = True
                    return
                s.status, s.reason = "rejected", f"проба не удалась: {str(e)[:80]}"
                report.append(s)
                return
            if not probes[s.chat_id].from_cache:
                # пауза короткая: она внутри семафора и держит слот, а чаты независимы
                await _pause(0.15, 0.35)

    await asyncio.gather(*(probe_one(s, ent) for s, ent in checked))
    for s, _ent in checked:
        if s.chat_id in probes:
            probes[s.chat_id].from_linked = s.from_linked
    evaluate_probes(probes, profile, lex, params, store)

    passed = []
    for s, ent in checked:
        p = probes.get(s.chat_id)
        if p is None:
            if not s.status:
                s.status, s.reason = "rejected", "не пробован (FloodWait)"
                report.append(s)
            continue
        s.lang, s.lang_share, s.activity, s.y_est = p.lang, p.lang_share, p.activity, p.y_est
        if not p.from_cache:
            store.save_probe(s.chat_id, p.lang, p.lang_share, p.activity, p.terms, p.hints)
        if p.reason:
            s.status, s.reason = "rejected", p.reason
            if p.reason.startswith("мусорный"):
                store.mark_junk(s.chat_id, p.reason)
            report.append(s)
        else:
            passed.append((s, ent, p))
    log.info("источники", f"проба: прошли {len(passed)} из {len(checked)}"
                         + (f" (из каталога/кеша: {sum(1 for c in passed if c[2].from_cache)})"
                            if passed else ""))

    # привязанные чаты проверенных каналов — в тот же раунд, иначе до людей дело не дойдёт.
    # Рекурсия не глубже одного шага: у чата-обсуждения своего linked_chat_id уже нет.
    if depth == 0 and params.linked_chats:
        new_ids = await _add_linked_chats(client, linked, pool, params, log, state)
        if new_ids:
            passed += await _qualify(client, new_ids, pool, profile, params, store, lex, log,
                                     report, budget, state, depth=1)
    return passed


EDGE_W = {"fwd": 1.0, "rec": 0.7, "link": 0.5}   # пересылка точнее всего, ссылка шумнее


async def _expand_graph(client, seeds: list, pool: _Pool, params, store, log,
                        state: DiscoveryState) -> list:
    """От зёрен: пересылки (без запросов), похожие каналы, ссылки t.me/@ (лимит).
    Каждой цели копится вес связей от РАЗНЫХ зёрен: чат, на который ссылаются несколько
    хороших чатов, — центральный в нише и проверяется первым."""
    from telethon.tl.types import Channel

    new: list = []
    resolves = 0
    known = {(s.username or "").lower(): cid for cid, (s, _) in pool.items.items() if s.username}

    def edge(seed_id: int, ent_or_id, kind: str, via: str):
        target = ent_or_id
        if not isinstance(target, int):
            added = pool.add(target, via)
            if added:
                new.append(added.chat_id)
            target = getattr(ent_or_id, "id", None)
        if target is None or target == seed_id or (seed_id, target) in state.graph_edges:
            return
        state.graph_edges.add((seed_id, target))
        state.graph_score[target] = state.graph_score.get(target, 0.0) + EDGE_W[kind]

    for s, ent, p in seeds:
        if state.stop:
            break
        fwd_names = set()
        for ch in (p.fwd_ents if p else []):
            fwd_names.add((ch.username or "").lower())
            edge(s.chat_id, ch, "fwd", f"граф: пересылка в {s.label()}")
        for h in (p.hints if p else []):
            kind = "fwd" if h.startswith("fwd:") else "link"
            u = h.removeprefix("fwd:")
            if u.lower() in fwd_names:
                continue
            if u.lower() in known:                     # уже в пуле: только усиливаем связь
                edge(s.chat_id, known[u.lower()], kind, "")
                continue
            if resolves >= params.graph_resolves:
                continue
            resolves += 1
            got = await _resolve(client, u, params, log, store, state)
            await _pause(1.5, 3.0)
            if isinstance(got, Channel):
                edge(s.chat_id, got, kind, f"граф: {'пересылка' if kind == 'fwd' else 'ссылка'} в {s.label()}")
                known[u.lower()] = got.id
            pool.seen_usernames.add(u.lower())
        if s.kind == "channel" and ent is not None:
            try:
                from telethon.tl.functions.channels import GetChannelRecommendationsRequest
            except ImportError:
                continue
            res = await _safe(lambda: client(GetChannelRecommendationsRequest(channel=ent)),
                              params, log, f"похожие на {s.label()}")
            for ch in (getattr(res, "chats", None) or []):
                edge(s.chat_id, ch, "rec", f"граф: похож на {s.label()}")
            await _pause(1.0, 2.0)
    top = sorted(((state.graph_score.get(i, 0.0), i) for i in new), reverse=True)[:3]
    names = [f"{pool.items[i][0].label()} ({sc:.1f})" for sc, i in top if i in pool.items]
    log.info("источники", f"граф: от {len(seeds)} зёрен новых кандидатов {len(new)} "
                         f"(разрешено ссылок {resolves})"
                         + (f"; больше всего связей: {', '.join(names)}" if names else ""))
    return new


def _register_seeds(passed: list, state: DiscoveryState, store, params, depth: int) -> int:
    n = 0
    for s, ent, p in passed:
        if p.y_est >= params.seed_min_y:
            state.add_seed(s, ent, p, p.y_est, depth)
            store.save_seed(params.cache_identity, s.chat_id, p.y_est, depth)
            n += 1
    return n


def _to_queue(passed: list, report: list, state: DiscoveryState, store, params, log, label: str):
    passed.sort(key=lambda x: (-x[2].y_est, -x[2].topic_share, -x[0].meta_score))
    room = max(0, params.source_cap - state.queued_total)
    queue = [(s, ent) for s, ent, _ in passed[:room]]
    state.queued_total += len(queue)
    for s, _ in queue:
        s.status, s.reason = "queued", "в очереди на чтение"
    for s, _, _ in passed[room:]:
        s.status, s.reason = "rejected", f"не вошёл в предел источников ({params.source_cap})"
        report.append(s)
    for s in report + [s for s, _ in queue]:
        store.upsert_source(s)
        store.save_decision(params.cache_identity, s)
    log.info("источники", f"{label}: в очереди на чтение {len(queue)}"
                         + (": " + ", ".join(f"{s.label()} (~{s.y_est:.1f}/нед)" for s, _ in queue[:6])
                            + (" …" if len(queue) > 6 else "") if queue else "")
                         + f"; зёрен всего {len(state.seeds)}")
    return queue


def load_saved_seeds(store, state: DiscoveryState, params, log) -> int:
    """Зёрна клиента из прошлых запусков: с них граф начинается сразу, без поиска."""
    from .probe import Probe
    n = 0
    for src, score in store.load_seeds(params.cache_identity):
        if src.chat_id in state.pool.exclude:
            continue
        cached = store.get_probe(src.chat_id, max_age_hours=24 * 30)
        probe = Probe(hints=list(cached["hints"]) if cached else [])
        state.add_seed(src, None, probe, score, 0)
        state.seeds[src.chat_id]["saved"] = True     # прочитать его тоже: там новые запросы
        n += 1
    if n:
        log.info("источники", f"зёрна из прошлых запусков: {n} (граф начнётся с них)")
    return n


async def saved_seed_queue(client, state, params, log):
    """Сначала дочитываем немного уже известных источников, не запуская расширение графа."""
    queue = []
    cap = min(3, params.source_cap)
    for z in list(state.seeds.values())[:cap]:
        src = z["src"]
        if not src.username or not state.pool._geo_ok(src, None):
            continue
        try:
            ent = await _safe(lambda: client.get_entity(src.username), params, log, src.label())
        except _Flood:
            state.stop = True
            break
        if ent is None or ent.id != src.chat_id or not state.pool.add(ent, "проверенный источник"):
            continue
        z["ent"], z["saved"] = ent, False  # расширять граф можно, ставить на чтение второй раз — нет
        src.add_via("проверенный источник")
        queue.append((src, ent))
    state.queued_total += len(queue)
    if queue:
        log.info("источники", f"быстрый старт: {len(queue)} проверенных источников до нового поиска")
    return queue


async def qualify_indexed_sources(client, source_ids, state, profile, params, store, lex, log):
    """Индекс подсказывает порядок, но не подтверждает доступ и тематику."""
    # Отдельный счётчик: быстрый проход не расходует раунды и лимит отбора живого поиска.
    fast = DiscoveryState(state.pool.exclude | set(state.pool.items), state.own_ent, state.pool.geo_terms)
    fast.own_names = state.own_names
    report = []
    try:
        async with asyncio.timeout(12):
            for sid in source_ids[:3]:
                src = store.get_source(sid)
                if (src is None or sid in fast.pool.exclude or not src.username
                        or src.username.lower() in fast.own_names):
                    continue
                ent = await _safe(lambda: client.get_entity(src.username), params, log, src.label())
                found = source_from_entity(ent)
                if found is not None and found.chat_id == sid and found.username:
                    fast.pool.add(ent, "полнотекстовый каталог")
            passed = await _qualify(client, list(fast.pool.items), fast.pool, profile, params, store, lex,
                                    log, report, {"checked": 0}, fast)
    except _Flood:
        state.stop = True
        return []
    except TimeoutError:
        log.info("источники", "быстрый проход не уложился в отведённое время")
        return []
    if fast.stop:
        state.stop = True
    passed.sort(key=lambda row: -row[2].y_est)
    return [(src, entity) for src, entity, _ in passed if src.username]


def _save_hit(store, ch, m, direct: set) -> bool:
    """Сохранить автора найденного сообщения как кандидата. True — если это новый человек.

    Глобальный поиск отдаёт сообщения вместе с авторами, а раньше из находки брался только
    чат — сам человек, написавший «ищу поставщика», терялся. Это самый дешёвый лид: запрос
    он уже написал, и ни проба чата, ни вычитывание сотен сообщений ради него не нужны.

    Чат регистрируем источником, иначе сообщению некуда ссылаться и ранжирование его не
    увидит. Пометка is_member сохраняет правду о том, что аккаунт в этом чате состоит.
    """
    from telethon.tl.types import PeerUser

    from .harvest import to_message

    sender = getattr(m, "from_id", None)
    if not isinstance(sender, PeerUser) or not (m.message or "").strip():
        return False                      # посты канала и служебные сообщения людьми не являются
    row = to_message(ch.id, m)
    if row is None:
        return False
    if store.get_source(ch.id) is None:
        store.upsert_source(Source(chat_id=ch.id, title=getattr(ch, "title", "") or "",
                                   username=(getattr(ch, "username", "") or ""),
                                   kind="group" if getattr(ch, "megagroup", False) else "channel",
                                   members=getattr(ch, "participants_count", 0) or 0,
                                   is_member=not getattr(ch, "left", True)))
    store.add_messages([row])
    new = sender.user_id not in direct
    direct.add(sender.user_id)
    return new


async def _resolve(client, name: str, params, log, store, state) -> object | None:
    """Резолв @имени через кеш. None — имени нет или лимит исчерпан.

    Telegram жёстко ограничивает contacts.ResolveUsername: открыть сотню новых имён за
    минуты может только парсер, и суточный лимит отвечает FloodWait на ~22 часа. Поэтому
    каждое имя резолвим один раз и исход храним: мёртвые имена иначе возвращаются в
    каждом запуске через ссылки в чужих чатах и жгут лимит впустую.
    """
    u = (name or "").lower().lstrip("@")
    if not u:
        return None
    known = store.known_name(u)
    if known == 0:
        state.names_skipped += 1
        return None                       # уже проверяли: такого имени нет
    ent = await _safe(lambda: client.get_entity(known or u), params, log, f"@{u}")
    state.names_resolved += 1
    if ent is None:
        # Не запоминаем имя мёртвым, пока аккаунт под подозрением: иначе ослепший
        # аккаунт отравит кеш, и живые каналы будут считаться несуществующими во всех
        # будущих запусках, уже с нормальных аккаунтов.
        state.name_misses += 1
        if state.name_misses >= BLIND_AFTER and not state.blind:
            state.blind = True
            log.error("источники", f"аккаунт не видит ни одного имени ({state.name_misses} подряд) — "
                                   f"похоже, ослеп: ограничение на резолв. Имена в кеш не пишем")
        if not state.blind:
            store.remember_name(u, 0)
        return None
    state.name_misses = 0                 # увидел хоть одно имя — значит зрячий
    state.blind = False
    store.remember_name(u, getattr(ent, "id", 0))
    return ent


async def graph_round(client, profile, params, store, lex, log, state: DiscoveryState):
    """Раунд графа: от лучших нерасширенных зёрен — новые кандидаты, отбор, новые зёрна."""
    state.round += 1
    report: list = []
    frontier = state.frontier(params)[:params.graph_seeds]
    seeds = []
    reread: list = []
    flooded = False
    for z in frontier:
        z["expanded"] = True
        if z["ent"] is None and z["src"].username and not flooded:
            try:
                z["ent"] = await _safe(lambda: client.get_entity(z["src"].username), params, log,
                                       z["src"].label())
            except _Flood:
                # лимит на открытие @имён: остальные зёрна уже не открыть, идём с теми, что есть
                flooded = True
                state.stop = True
                continue
            await _pause(0.5, 1.0)
        if z["ent"] is not None:
            seeds.append((z["src"], z["ent"], z["probe"]))
            if z.get("saved"):
                added = state.pool.add(z["ent"], "зерно из прошлых запусков")
                if added:
                    reread.append(added.chat_id)
    depth = min((z["depth"] for z in frontier), default=0) + 1
    try:
        new_ids = await _expand_graph(client, seeds, state.pool, params, store, log, state)
    except _Flood:
        new_ids = []
        log.warn("источники", "граф прерван из-за FloodWait")
    new_ids = reread + [i for i in new_ids if i not in reread]
    budget = {"checked": 0}
    passed = await _qualify(client, new_ids, state.pool, profile, params, store, lex, log, report,
                            budget, state) if new_ids else []
    n_seeds = _register_seeds(passed, state, store, params, depth)
    log.info("источники", f"раунд {state.round} (граф, ступень {depth}): прошли {len(passed)}, "
                         f"новых зёрен {n_seeds}")
    return _to_queue(passed, report, state, store, params, log, f"раунд {state.round}"), report


async def _web_candidates(client, queries: list, pool: _Pool, params, store, log, state) -> int | None:
    """Кандидаты из статей: поиск в интернете → @username → чат в Telegram.
    None — поисковик недоступен. Проверяем в Telegram самые советуемые (web_resolves за раунд):
    каждое разрешение имени — запрос к Telegram с жёстким лимитом."""
    if state.web is None:
        if params.source == "youtube":
            from .youtube import YouTubeFinder
            state.web = YouTubeFinder(store, params, log)
        else:
            from .websearch import WebFinder
            state.web = WebFinder(store, params, log)
        # YouTube должен знать имена клиента: его собственные видео попадутся в выдаче
        if hasattr(state.web, "add_own"):
            state.web.add_own(state.own_names)
    web = state.web
    for q in queries:
        state.used.add(q.lower())
    ranked = await web.run(queries)
    if web.blocked and not ranked:
        return None
    todo = [n for n in sorted(web.score, key=lambda n: -web.score[n])
            if n not in state.web_resolved and n not in pool.seen_usernames
            # имя клиента отсеиваем ДО резолва: иначе тратим запрос к Telegram и паузу
            # на канал, который всё равно выбросит pool.exclude
            and n not in state.own_names][:params.web_resolves]
    added = 0
    # Резолвим именами параллельно: по одному с паузой 0.8–1.6 с это 25 имён ≈ 30 с,
    # и покупатель всё это время смотрит на спиннер. Лимит Telegram считает запросы,
    # а не темп, поэтому небольшая параллельность его не приближает.
    sem = asyncio.Semaphore(params.resolve_concurrency)

    async def one(name):
        if state.stop:
            return None
        async with sem:
            state.web_resolved.add(name)
            ent = await _resolve(client, name, params, log, store, state)
            await _pause(0.3, 0.7)
            return name, ent

    for name, ent in [r for r in await asyncio.gather(*(one(n) for n in todo)) if r]:
        if ent is None:
            continue
        s = pool.add(ent, web.via(name))
        if s is not None:
            state.web_by_id[s.chat_id] = web.score[name]
            if not s.about:
                s.about = web.context(name)[:300]
            added += 1
        elif getattr(ent, "id", None) in pool.items:
            state.web_by_id[ent.id] = max(state.web_by_id.get(ent.id, 0.0), web.score[name])
    where = "из YouTube" if params.source == "youtube" else "из статей"
    log.info("источники", f"раунд {state.round}: {where} проверено в Telegram {len(todo)} имён, "
                         f"новых чатов/каналов {added}"
                         + (f"; по кешу имён пропущено {state.names_skipped} "
                            f"(их резолв Telegram уже отклонил)" if state.names_skipped else ""))
    return added


async def discover_round(client, profile, params, store, lex, log, state: DiscoveryState,
                          queries: list, *, via_web: bool | None = None):
    """Один раунд поиска: запросы → кандидаты → отбор → проба → граф.
    Возвращает (очередь [(Source, entity)] по убыванию пользы, отброшенные для отчёта)."""
    from telethon.tl.functions.contacts import SearchRequest
    from telethon.tl.types import Channel

    state.round += 1
    first = state.round == 1
    pool, own_ent = state.pool, state.own_ent
    before = set(pool.items)
    report: list = []

    try:
        if first:
            # каталог прошлых запусков (для любых клиентов)
            catalog = store.catalog(max_age_days=30)
            if catalog:
                plem = profile_lemmas(profile)
                tf = TfIdf([t for _, t in catalog] + [plem], lex.stopwords)
                pv = profile_vector(tf, profile)
                core = core_terms(tf, profile)
                sims = sorted(((topic_score(tf, t, pv, core), s) for s, t in catalog),
                              key=lambda x: -x[0])
                picked = [s for sim, s in sims if sim >= CATALOG_MIN][:params.index_candidates]
                n_cat = 0
                for s in picked:
                    if s.chat_id in pool.exclude:
                        continue
                    ent = await _resolve(client, s.username, params, log, store, state)
                    if ent is not None and pool.add(ent, "каталог (прошлые запуски)"):
                        n_cat += 1
                    await _pause(0.5, 1.0)
                log.info("источники", f"каталог: {n_cat} близких по теме из {len(catalog)} известных чатов")

        # поиск через интернет: статьи и подборки, где люди советуют чаты
        n_search = 0
        use_web = params.web_search if via_web is None else via_web
        web_ok = use_web
        if web_ok:
            n_web = await _web_candidates(client, queries, pool, params, store, log, state)
            web_ok = n_web is not None
        if use_web and not web_ok:
            log.warn("источники", f"{'YouTube' if params.source == 'youtube' else 'поиск в интернете'} "
                                  "недоступен — в этом раунде ищем по названиям в Telegram")
            from .profile import _fallback_queries
            queries = _fallback_queries(profile, set(state.used), params.queries_per_round)
        # поиск по названиям в Telegram (если поиск в интернете выключен или недоступен)
        for q in ([] if web_ok else queries):
            if state.stop:
                break
            state.used.add(q.lower())
            res = await _safe(lambda: client(SearchRequest(q=q, limit=params.search_limit)),
                              params, log, f"поиск «{q}»")
            for ch in (getattr(res, "chats", None) or []):
                if pool.add(ch, f"поиск: {q}"):
                    n_search += 1
            await _pause(2.0, 4.0)
        if not web_ok:
            log.info("источники", f"раунд {state.round}: поиск по названиям, новых {n_search} по "
                                 f"{len(queries)} запросам ({', '.join(queries[:4])}{' …' if len(queries) > 4 else ''})")

        if first and own_ent is not None:
            # похожие каналы к каналу клиента
            try:
                from telethon.tl.functions.channels import GetChannelRecommendationsRequest
                res = await _safe(lambda: client(GetChannelRecommendationsRequest(channel=own_ent)),
                                  params, log, "похожие каналы")
                n_rec = sum(1 for ch in (getattr(res, "chats", None) or [])
                            if pool.add(ch, "похожие каналы"))
                log.info("источники", f"похожие каналы: {n_rec}")
            except ImportError:
                log.info("источники", "похожие каналы недоступны в этой версии Telethon")

        if params.search_messages and not state.msg_search_off:
            # Один раз проверяем, жив ли глобальный поиск на этом аккаунте: он отдаёт
            # сообщения только из чатов, где аккаунт состоит, и у аккаунта без групп
            # пуст всегда. Раньше это выяснялось ценой 12 запросов с паузами (~37 с)
            # в каждом раунде, причём ответ был известен заранее.
            if state.msg_search_ok is None:
                from .keywords import search_alive
                state.msg_search_ok = await search_alive(client, params, log)
                if not state.msg_search_ok:
                    state.msg_search_off = True
        if params.search_messages and not state.msg_search_off:
            # глобальный поиск по сообщениям публичных чатов. В результат берём только
            # публичные группы и каналы, где аккаунт НЕ состоит: личные диалоги и чаты
            # самого аккаунта не используются.
            since = datetime.now(timezone.utc) - timedelta(days=params.days)
            unused = [p for p in profile.buyer_phrases if p.lower() not in state.used_phrases]
            phrases = unused[:params.phrases_per_round]
            hits_total, new_chats = 0, 0
            raw_total, own_total, fresh_total, other_total = 0, 0, 0, 0
            direct_total = 0                 # людей, взятых прямо из находок поиска
            direct = state.direct_people
            for phrase in phrases:
                if state.stop:
                    break
                state.used_phrases.add(phrase.lower())

                async def _search(phrase=phrase):
                    return [m async for m in client.iter_messages(None, search=phrase,
                                                                  limit=params.phrase_hits)]
                for m in await _safe(_search, params, log, f"поиск фразы «{phrase}»") or []:
                    raw_total += 1
                    ch = getattr(m, "chat", None)
                    # возраст сообщения не важен: чат, где когда-то писали «куплю айфон», — кандидат;
                    # живой ли он сейчас, решит проба
                    fresh = bool(m.date and m.date >= since)
                    if fresh:
                        fresh_total += 1
                    if not isinstance(ch, Channel) or not (getattr(ch, "username", None)
                                                           or getattr(ch, "usernames", None)):
                        other_total += 1    # личные диалоги, закрытые чаты
                        continue
                    # Автор найденного сообщения — уже готовый кандидат, и это самый
                    # дешёвый лид из всех: человек прямо написал то, что ищет клиент, и
                    # ради него не нужно ни пробовать чат, ни вычитывать его целиком.
                    # Берём и в чатах, где аккаунт состоит: группа публичная, а в общий
                    # пул источников такой чат всё равно не попадёт (ниже continue).
                    if fresh and _save_hit(store, ch, m, direct):
                        direct_total += 1
                    if not getattr(ch, "left", True):
                        own_total += 1
                        continue            # аккаунт состоит в этом чате: личное, не трогаем
                    existed = ch.id in pool.items
                    s = pool.add(ch, f"фраза: {phrase}") or pool.items.get(ch.id, (None,))[0]
                    if s is not None:
                        s.hits += 1
                        hits_total += 1
                        if not existed:
                            new_chats += 1
                await _pause(2.0, 4.0)
            if phrases:
                log.info("источники", f"раунд {state.round}: поиск по сообщениям, фраз {len(phrases)}, "
                                      f"найдено сообщений {raw_total} (свежих {fresh_total}, в чатах "
                                      f"аккаунта {own_total}, личные/закрытые {other_total}), "
                                      f"подходящих {hits_total}, новых чатов {new_chats}, "
                                      f"людей прямо из находок {direct_total} "
                                      f"({'; '.join(phrases[:3])}{' …' if len(phrases) > 3 else ''})")
                # Глобальный поиск Telegram отдаёт сообщения только из чатов, где аккаунт
                # состоит. У свежего аккаунта без групп он всегда пуст и впустую съедает
                # ~40 с за раунд, поэтому после двух пустых раундов подряд выключаем его.
                # Найденные люди — тоже результат: ради них поиск стоит держать включённым,
                # даже когда новых чатов он не приносит.
                if new_chats == 0 and fresh_total == 0 and direct_total == 0:
                    state.msg_search_empty += 1
                    # второго шанса не даём: раунд поиска стоит ~40 с, а пустой первый
                    # раунд на этих аккаунтах всегда означает пустой и следующий
                    if state.msg_search_empty >= 1:
                        state.msg_search_off = True
                        log.info("источники", "поиск по сообщениям ничего не даёт на этом "
                                              "аккаунте (он не состоит в группах) — отключаю "
                                              "до конца запуска, чтобы не терять время")
                else:
                    state.msg_search_empty = 0
    except _Flood:
        log.warn("источники", "поиск прерван из-за FloodWait, работаем с тем, что нашли")

    new_ids = [i for i in pool.items if i not in before]
    log.info("источники", f"раунд {state.round}: новых кандидатов {len(new_ids)} "
                         f"(всего в пуле {len(pool.items)})"
                         + (f"; без упоминания места отсеяно {pool.geo_rejected}"
                            if pool.geo_terms else ""))
    budget = {"checked": 0}
    passed = await _qualify(client, new_ids, pool, profile, params, store, lex, log, report,
                            budget, state) if new_ids else []

    n_seeds = _register_seeds(passed, state, store, params, 0)
    if n_seeds:
        log.info("источники", f"раунд {state.round}: новых зёрен {n_seeds} (всего {len(state.seeds)})")
    queue = _to_queue(passed, report, state, store, params, log, f"раунд {state.round}")
    return queue, report
