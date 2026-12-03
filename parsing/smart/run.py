"""Умный парсинг людей: точка входа.

    python -m parsing.smart --channel @client_channel
    python -m parsing.smart --channel @client_channel --days 14 --max-sources 30 --llm-budget 25
    python -m parsing.smart --channel @client_channel --offline      # пересчёт без Telegram

На выходе: data/smart_leads/<канал>_<дата>.xlsx (+ .log рядом).
"""
from __future__ import annotations

import argparse
import asyncio
import math
import os
import signal
import sys
from datetime import datetime, timedelta, timezone

from telethon.errors import ChannelPrivateError, UsernameInvalidError, UsernameNotOccupiedError

from . import interest, scoring
from .audience import exclude_audience, load_audience
from .enrich import enrich_authors, refresh_access
from .export_excel import write_report
from .junk import filter_sources
from .members import collect_members
from .llm_judge import LLMJudge, llm_available, llm_usage
from .keywords import audience_vocabulary, ground_profile, harvest_terms, product_matcher
from .websearch import ensure_web_queries, generate_web_queries
from .youtube import ensure_yt_queries, generate_yt_queries
from .profile import (Profile, build_profile, ensure_product_keywords, ensure_query_pool, reset_if_outdated,
                      generate_queries)
from .relevance import try_embedder
from .runlog import RunLog
from .settings import OUT_DIR, Params
from .store import Store
from .textproc import Lexicon, lemmatizer


def goal_qualified(verdict, params) -> bool:
    # Явная цель не допускает выдачу непроверенных людей даже при исчерпании LLM.
    return not params.goal or (verdict is not None and verdict.role == "buyer"
                               and verdict.topic >= params.llm_min_topic)


class ChannelProfileUnavailable(RuntimeError):
    """Текущий клиент Telegram не смог открыть канал для построения профиля."""


async def _build_profile(client, params, lex, log, use_llm):
    try:
        return await build_profile(client, params, lex, log, use_llm)
    except (ChannelPrivateError, UsernameInvalidError, UsernameNotOccupiedError) as error:
        raise ChannelProfileUnavailable(str(error)) from error
    except ValueError as error:
        # Telethon преобразует UsernameNotOccupiedError при get_entity в ValueError.
        if isinstance(error.__cause__, UsernameNotOccupiedError):
            raise ChannelProfileUnavailable(str(error)) from error
        raise


def default_out(channel: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return os.path.join(OUT_DIR, f"{channel}_{stamp}.xlsx")


CONNECT_TIMEOUT = 45  # сек на подключение одного аккаунта, дальше пробуем следующий


def _session_order(sessions: list, preferred: str) -> list:
    """Сначала аккаунт из --session (если задан), затем остальные по порядку."""
    name = lambda p: os.path.splitext(os.path.basename(p))[0]  # noqa: E731
    first = [p for p in sessions if preferred and name(p) == preferred]
    return first + [p for p in sessions if p not in first]


def _why_dead(e: Exception) -> str:
    n = type(e).__name__
    if n == "AuthKeyDuplicatedError":
        return "ключ сессии аннулирован (использовался с двух IP одновременно) — войдите заново"
    if n in ("AuthKeyUnregisteredError", "SessionRevokedError", "SessionExpiredError"):
        return "сессия отозвана или устарела — войдите заново"
    if n in ("UserDeactivatedError", "UserDeactivatedBanError"):
        return "аккаунт удалён или заблокирован"
    if isinstance(e, asyncio.TimeoutError):
        return f"не подключился за {CONNECT_TIMEOUT} с (сеть, прокси или VPN)"
    return f"{n}: {str(e)[:120]}"


async def _open_client(params: Params, log: RunLog):
    """Подключает первый рабочий аккаунт: если текущий не работает, берёт следующий."""
    from accounts.manager import create_client, get_session_files

    sessions = get_session_files()
    if not sessions:
        raise RuntimeError("нет аккаунтов в sessions/ — добавьте через «Управление аккаунтами»")
    if params.session and not any(os.path.splitext(os.path.basename(p))[0] == params.session
                                  for p in sessions):
        log.warn("старт", f"сессия {params.session} не найдена — пробуем остальные")

    failed = []
    for path in _session_order(sessions, params.session):
        acc = os.path.splitext(os.path.basename(path))[0]
        client = None
        try:
            client = create_client(path)
            await asyncio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT)
            if not await client.is_user_authorized():
                raise RuntimeError("не авторизована")
            await client.get_me()  # проверяем, что аккаунт реально отвечает
            if failed:
                log.info("старт", f"не сработали: {', '.join(failed)}")
            log.info("старт", f"читающий аккаунт: {acc}")
            client._smart_session_name = acc   # noqa: SLF001 — для сохранения сессии в базу в конце
            return client
        except Exception as e:  # noqa: BLE001 — любой сбой аккаунта: пробуем следующий
            reason = _why_dead(e)
            log.warn("старт", f"аккаунт {acc} не работает: {reason}")
            failed.append(acc)
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
    raise RuntimeError(f"ни один аккаунт не подключился ({len(failed)} шт.): "
                       f"{', '.join(failed)}. Подробности выше в логе.")


def make_exclusion_check(params: Params, log: RunLog):
    """Исключаем тех, кому уже писали, и стоп-лист из базы рассылок (data/database.db)."""
    if not params.check_contacted:
        return None
    try:
        from data import analytics as an
        an.init_analytics()
    except Exception as e:  # noqa: BLE001
        log.warn("исключения", f"база рассылок недоступна, проверка пропущена: {e}")
        return None

    def check(people: list) -> dict:
        names = [c.author.username for c in people if c.author and c.author.username]
        contacted = an.already_contacted(names)
        with an._conn() as conn:  # noqa: SLF001 — нужен ещё и матч по peer_id
            sent_ids = {str(r[0]) for r in conn.execute(
                "SELECT DISTINCT peer_id FROM sends WHERE status='sent' AND peer_id IS NOT NULL")}
        out = {}
        for c in people:
            uname = (c.author.username or "").lower() if c.author else ""
            uid = str(c.msg.sender_id)
            if (uname and uname in contacted) or uid in sent_ids:
                out[c.msg.sender_id] = "уже писали (база рассылок)"
            elif (uname and an.is_suppressed(uname)) or an.is_suppressed(uid):
                out[c.msg.sender_id] = "в стоп-листе"
        return out

    return check



def _rank_people(read: list, store, profile, lex, params, now, own_ids, audience: set,
                 exclusion, embedder):
    """Лёгкий пересчёт между волнами: правила без LLM и без обращений к Telegram.
    Возвращает (достаточно сильные для остановки чтения, все). Это только решение «хватит ли читать»,
    в отчёт этот порог не влияет."""
    quiet = RunLog(echo=False)
    sources = {s.chat_id: s for s in read}
    since = now - timedelta(days=params.days)
    messages = store.load_messages(list(sources), since)
    posts = store.load_posts(list(sources))
    authors = store.get_authors({m.sender_id for m in messages})
    sources, messages, _ = filter_sources(sources, messages, authors, lex, params, store, quiet,
                                          quiet=True)
    prep = scoring.prepare(profile, sources, messages, posts, authors, lex, params, now, own_ids,
                           quiet, embedder)
    scoring.apply_verdicts(prep, {}, params, lex)
    people, _ = scoring.aggregate(prep, sources, params, quiet, exclusion)
    people = [c for c in people if c.msg.sender_id not in audience]
    ranked, _ = scoring.finalize(people, lex, params, now)
    # био ещё не загружено (A занижен), поэтому считаем оптимистично: как если бы человек был ЛПР.
    # Иначе порог 35 недостижим и подсчёт всегда нулевой, а чтение никогда не останавливается.
    return [c for c in ranked
            if (c.pqi / (0.5 + 0.5 * c.a) if c.a < 1 else c.pqi) >= params.stop_pqi], ranked


async def run_smart_parse(params: Params, client=None, echo: bool = True, *, on_people=None,
                          on_found=None, handle_signals: bool = True, on_sources=None) -> str:
    """Полный прогон. Возвращает путь к Excel.

    on_people(people) — вызывается перед записью отчёта со списком найденных людей и следом
    запасом (params.reserve); так их забирает мини-приложение. on_found(people) — отдаёт людей
    по мере нахождения: как только после полной проверки появляется кто-то новый, не дожидаясь
    конца прогона (каждый человек приходит один раз); с ним поиск заканчивается, когда отдано
    params.people человек, кроме непрерывного режима радара. handle_signals=False — не трогать Ctrl+C: нужно, когда парсинг идёт внутри
    чужого процесса (веб-сервиса), у которого свои обработчики сигналов."""
    if not params.channel:
        raise RuntimeError("не указан канал клиента")
    out_path = params.out or default_out(params.channel)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    log = RunLog(os.path.splitext(out_path)[0] + ".log", echo=echo)
    store = Store(params.db_path)
    run_id = store.start_run(params.cache_identity)
    now = datetime.now(timezone.utc)
    lex = Lexicon()
    own_client = False
    stop = {"v": False}
    loop = asyncio.get_running_loop()

    def _on_sigint() -> None:
        stop["v"] = True
        if state_ref.get("state") is not None:
            state_ref["state"].stop = True
        log.warn("стоп", "Ctrl+C: заканчиваю текущий шаг и сохраняю отчёт по тому, что уже собрано. "
                        "Нажмите Ctrl+C ещё раз, чтобы прервать сразу без отчёта")
        try:
            loop.remove_signal_handler(signal.SIGINT)   # второй Ctrl+C — обычное прерывание
        except Exception:  # noqa: BLE001
            pass

    state_ref: dict = {}
    index_task: asyncio.Task | None = None
    audience_task: asyncio.Task | None = None
    deadline = None
    if params.max_minutes and params.max_minutes > 0 and not params.offline:
        def _on_deadline() -> None:
            if not stop["v"]:
                stop["v"] = True
                if state_ref.get("state") is not None:
                    state_ref["state"].stop = True
                log.warn("стоп", f"лимит времени {params.max_minutes:g} мин: заканчиваю текущий шаг и "
                                 "собираю отчёт по уже найденному")
        deadline = loop.call_later(params.max_minutes * 60, _on_deadline)
    sigint_installed = False
    if handle_signals:
        try:
            loop.add_signal_handler(signal.SIGINT, _on_sigint)
            sigint_installed = True
        except (NotImplementedError, RuntimeError):
            pass   # Windows: мягкая остановка недоступна, Ctrl+C прерывает сразу
    try:
        log.info("старт", f"канал @{params.channel}; нужно людей: {params.people}; окно "
                          f"{params.days} дн.; лемматизация: {lemmatizer().backend}")
        purged = store.purge(params.retention_days)
        if purged:
            log.info("старт", f"удалено старых сообщений (>{params.retention_days} дн.): {purged}")

        use_llm = False
        if params.no_llm:
            log.info("LLM", "выключен параметром --no-llm")
        else:
            ok, info = llm_available(params.llm_chain, log)
            use_llm = ok
            log.info("LLM", info if ok else f"недоступен ({info}) — работаем только на правилах")

        if not params.offline and client is None:
            client = await _open_client(params, log)
            own_client = True
        own_ids: set = set()
        if client is not None:
            me = await client.get_me()
            own_ids.add(me.id)

        # 1. профиль клиента
        profile = None
        ppath = params.profile_path()
        if os.path.exists(ppath) and not params.rebuild_profile:
            profile = Profile.load(ppath)
            log.info("профиль", f"взят сохранённый профиль {ppath} (правки вручную учитываются)")
        elif params.offline:
            raise RuntimeError(f"нет сохранённого профиля {ppath} — сначала запустите без --offline")
        else:
            profile = await _build_profile(client, params, lex, log, use_llm)
            profile.save(ppath)
            log.info("профиль", f"сохранён: {ppath}")
        changed = reset_if_outdated(profile, log)
        if (client is not None and not params.offline and not profile.audience_vocab
                and not profile.keywords_checked):
            # язык аудитории клиента — образец для нейросети; слова, придуманные без него,
            # создаются заново
            profile.audience_vocab = await audience_vocabulary(client, params, lex, log)
            if profile.audience_vocab:
                profile.product_keywords, profile.buyer_phrases = [], []
                changed = True
        if await ensure_product_keywords(profile, use_llm and not params.offline, log, lex.stopwords):
            changed = True
        if not (params.offline or params.finish) and await ensure_query_pool(profile, use_llm, log, params):
            changed = True
        if getattr(profile, "geo", ""):
            # Локальная ниша ищется только внутри Telegram. Отключаем здесь, а не внутри
            # поиска: иначе порция запросов берётся из yt_queries, и поиску чатов достаются
            # видеозапросы вроде «обзор гидронагнетателей 2026» вместо «Раменское чат».
            params.web_search = False
            # Городские чаты живут по другим правилам, чем тематические сообщества, и
            # общие пороги их не пропускают. Правим только для ниш с местом: у обычных
            # клиентов поиск остаётся прежним.
            params.junk_dups = max(params.junk_dups, params.local_junk_dups)
            params.junk_bots = max(params.junk_bots, params.local_junk_bots)
            params.probe_cap = max(params.probe_cap, params.local_probe_cap)
            params.days = max(params.days, params.local_days)
            params.search_terms = max(params.search_terms, params.local_search_terms)
            log.info("профиль", f"локальный режим отбора: мусор {params.junk_dups:.2f}/{params.junk_bots:.2f}, "
                                f"проба до {params.probe_cap} чатов, окно {params.days} дн., "
                                f"маркеров запроса {params.search_terms}")
        if params.web_search and not (params.offline or params.finish):
            ensure = ensure_yt_queries if params.source == "youtube" else ensure_web_queries
            if await ensure(profile, use_llm, log, params):
                changed = True
        if (params.validate and client is not None and not (params.offline or params.finish)
                and await ground_profile(client, profile, params, log)):
            changed = True
        if changed:
            profile.save(ppath)
        terms = harvest_terms(profile, params, lex)
        if terms:
            log.info("сбор", "читаем чаты точечно — поиск внутри чата по: " + ", ".join(terms))
        if profile.seller_phrases:
            lex = Lexicon(extra_seller=profile.seller_phrases)

        # 2. аудитория клиента (нужна и для подсчёта по ходу, и для финальной проверки).
        #    Собирается она долго — на живом канале это 29 с на 546 авторов комментариев, —
        #    но до первых прочитанных чатов не нужна никому. Поэтому пусть считается
        #    параллельно с поиском источников, а дождёмся её перед первым подсчётом людей.
        audience_task = asyncio.create_task(load_audience(client, params, store, log))
        audience: set = set()
        client_group = None

        async def ready_audience():
            """Дождаться аудитории клиента. Повторный вызов бесплатен."""
            nonlocal audience, client_group
            try:
                audience, client_group = await audience_task
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — без аудитории прогон возможен, просто строже
                log.warn("аудитория", f"не удалось собрать аудиторию клиента: {str(e)[:80]}")
                audience, client_group = set(), None
            return audience, client_group

        exclusion = make_exclusion_check(params, log)
        embedder = try_embedder(params.embeddings_model, log) if params.embeddings else None
        goal = max(params.people, math.ceil(params.people * params.overshoot))

        def count_now(read: list) -> int:
            """Сколько подходящих людей уже есть (по правилам, без LLM и обращений к Telegram)."""
            return len(_rank_people(read, store, profile, lex, params, now, own_ids, audience,
                                    exclusion, embedder)[0])

        # 3. источники: раунды поиска. Читаем волнами, пока не наберём нужное число людей;
        #    если очередь кончилась, а людей мало, берём следующую порцию запросов
        #    (когда пул из 50 кончился, нейросеть генерирует новые 50) и ищем ещё раз
        queue: list = []
        read: list = []
        report: list = []
        pos = 0
        state = None
        empty_rounds = 0
        refills = 0
        web_refills = 0
        if params.offline or params.finish:
            # прочитанные раньше: «взят» и «в очереди», но уже прочитанные (запуск прервали)
            report = store.load_decisions(params.cache_identity)
            read = [s for s in report if s.status == "selected"
                    or (s.status == "queued" and s.harvested_at)]
            for s in read:
                s.status, s.reason = "selected", "прочитан"
            log.info("источники", f"{'офлайн' if params.offline else 'дособираем отчёт'}: "
                                  f"{len(read)} уже прочитанных источников, без нового поиска")
        else:
            from .discovery import (build_queries, discover_round, graph_round, load_saved_seeds,
                                    saved_seed_queue, start_discovery)
            from .harvest import harvest
            # для локальной ниши чаты обязаны упоминать место: город в названии или описании
            geo_terms = ([profile.geo] + list(profile.geo_terms)) if getattr(profile, "geo", "") else None
            if params.radar_continuous and os.getenv("MINIAPP_CATALOG_FAST_START", "").lower() in {"1", "true", "yes"}:
                from .catalog_index import lookup_source_ids
                # База даёт только подсказки. Своя read-only сессия SQLite не держит
                # основной цикл событий и не забирает Telegram-аккаунт.
                phrases = tuple(dict.fromkeys((*params.radar_keywords, *profile.search_queries,
                                               *profile.topic_terms, *build_queries(profile, params))))
                index_task = asyncio.create_task(asyncio.to_thread(
                    lookup_source_ids, params.db_path, phrases, now - timedelta(days=params.days), limit=8))
            state = await start_discovery(client, params, own_ids, log, geo_terms)
            state_ref["state"] = state
            if params.reset_seeds:
                log.info("источники", f"зёрна клиента сброшены: удалено {store.clear_seeds(params.cache_identity)}")
            if params.graph and not params.reset_seeds:
                load_saved_seeds(store, state, params, log)
                if params.prioritize_saved_sources and not params.discovery_first:
                    queue.extend(await saved_seed_queue(client, state, params, log))
                    report.extend(src for src, _ in queue)

        async def take_queries(*, telegram=False) -> list:
            """Следующая порция запросов; если пул кончился, просим нейросеть новые."""
            nonlocal refills
            if params.web_search and not telegram:
                return await take_web_queries()
            def title_pool():
                return list(dict.fromkeys([*params.radar_keywords, *getattr(profile, "search_queries", []),
                                            *build_queries(profile, params)])) if telegram else build_queries(profile, params)
            pool = title_pool()
            unused = [q for q in pool if q.lower() not in state.used]
            if not unused and refills < params.query_refills:
                refills += 1
                good = [s.title for s in read if s.y_est > 0][:12]
                log.info("поиск", f"пул запросов исчерпан — просим {params.queries_target} новых "
                                  f"(догенерация {refills} из {params.query_refills})")
                more = await generate_queries(profile, use_llm, log, set(state.used) | {q.lower() for q in pool},
                                              good, params.queries_target, params.languages, "chats")
                profile.community_queries = list(profile.community_queries) + more
                profile.save(ppath)
                unused = [q for q in title_pool() if q.lower() not in state.used]
            return unused[:params.queries_per_round]

        async def take_web_queries() -> list:
            """Порция запросов для поисковика; пул кончился — нейросеть пишет новые."""
            nonlocal web_refills
            yt = params.source == "youtube"
            field_name = "yt_queries" if yt else "web_queries"
            gen = generate_yt_queries if yt else generate_web_queries
            unused = [q for q in getattr(profile, field_name) if q.lower() not in state.used]
            if not unused and web_refills < params.query_refills:
                web_refills += 1
                good = [s.title for s in read if s.y_est > 0][:12]
                log.info("интернет", f"запросы для поисковика кончились — просим "
                                     f"{params.web_queries_target} новых (догенерация {web_refills} из "
                                     f"{params.query_refills})")
                pool_now = getattr(profile, field_name)
                more = await gen(profile, use_llm, log, set(state.used) | {q.lower() for q in pool_now},
                                 params.web_queries_target, params.languages, good)
                setattr(profile, field_name, list(pool_now) + more)
                profile.save(ppath)
                unused = [q for q in getattr(profile, field_name) if q.lower() not in state.used]
            return unused[:params.web_queries_per_round]

        async def radar_round():
            # Граф и YouTube не вытесняют прямой поиск в Telegram даже когда дают находки.
            modes = ("telegram", "graph", "web") if params.web_search else ("telegram", "graph")
            start = state.round % len(modes)
            for mode in modes[start:] + modes[:start]:
                if mode == "graph":
                    if params.graph and state.frontier(params):
                        return await graph_round(client, profile, params, store, lex, log, state)
                else:
                    queries = await take_queries(telegram=(mode == "telegram"))
                    if queries:
                        return await discover_round(client, profile, params, store, lex, log, state,
                                                    queries, via_web=(mode == "web"))
            return None

        async def new_round() -> bool:
            """Новый раунд поиска. False — искать больше нечем."""
            nonlocal empty_rounds
            if (params.offline or params.finish or stop["v"] or state.round >= params.max_rounds
                    or (not params.radar_continuous and empty_rounds >= params.max_empty_rounds)
                    or (params.radar_continuous and state.stop)):
                return False
            if params.radar_continuous:
                found = await radar_round()
                if found is None:
                    return False
                q, rej = found
            else:
                # зёрен достаточно (или поиск буксует) — идём по графу от зёрен;
                # иначе ищем новые чаты по запросам, пока не наберётся min_seeds
                graph_ready = params.graph and state.frontier(params) and (
                    len(state.seeds) >= params.min_seeds or empty_rounds >= 1)
                if graph_ready:
                    q, rej = await graph_round(client, profile, params, store, lex, log, state)
                else:
                    queries = await take_queries()
                    if queries:
                        q, rej = await discover_round(client, profile, params, store, lex, log, state,
                                                      queries)
                    elif params.graph and state.frontier(params):
                        q, rej = await graph_round(client, profile, params, store, lex, log, state)
                    else:
                        log.warn("поиск", "новые запросы закончились, расширять граф не от чего")
                        return False
            queue.extend(q)
            report.extend(rej)
            report.extend(src for src, _ in q)
            empty_rounds = 0 if q else empty_rounds + 1
            if not q:
                log.warn("поиск", f"раунд {state.round} не дал новых подходящих чатов")
            log.step(f"Раунд {state.round}: новых чатов в очереди", len(q))
            return True

        async def read_index_wave() -> bool:
            nonlocal index_task
            if state is not None and index_task is not None and index_task.done() and not (state.stop or stop["v"]):
                from .discovery import qualify_indexed_sources
                from .harvest import harvest

                lookup, index_task = index_task, None
                try:
                    ids = lookup.result()
                except Exception:  # noqa: BLE001 — сбой индекса не лишает пользователя живого поиска
                    ids = []
                    log.warn("источники", "индекс недоступен, продолжаем обычный поиск")
                if not ids:
                    return False
                cached_wave = await qualify_indexed_sources(client, ids, state, profile, params, store, lex, log)
                if state.stop or stop["v"]:
                    return False
                # Один короткий проход тем же аккаунтом. Сбой или долгий ответ не
                # должны отнять у живого поиска весь бюджет; готовое не теряем.
                before = len(read)
                try:
                    async with asyncio.timeout(20):
                        for src, ent in cached_wave:
                            if stop["v"]:
                                break
                            seen = await harvest(client, [(src, ent)], params, store, log, terms)
                            if src.chat_id not in seen:
                                break
                            src.status, src.reason = "selected", "прочитан (полнотекстовый каталог)"
                            store.save_decision(params.cache_identity, src)
                            state.pool.items[src.chat_id] = (src, ent)
                            state.pool.seen_usernames.add(src.username.lower())
                            read.append(src)
                            report.append(src)
                except TimeoutError:
                    log.info("источники", "лимит чтения быстрой порции, продолжаем живой поиск")
                if len(read) > before:
                    log.info("источники", f"индекс: прочитано {len(read) - before} источников")
                    return True
            return False

        async def read_next_wave() -> bool:
            nonlocal pos
            if params.offline or params.finish or stop["v"]:
                return False
            if await read_index_wave():
                return True
            while pos >= len(queue):
                if not await new_round():
                    return False
                # Индекс не ждём, но подбираем его готовый ответ между пустыми раундами.
                if pos >= len(queue) and await read_index_wave():
                    return True
            batch = queue[pos:pos + max(1, params.wave)]
            pos += len(batch)
            await harvest(client, batch, params, store, log, terms)
            for src, _ in batch:
                src.status, src.reason = "selected", "прочитан"
                store.save_decision(params.cache_identity, src)   # чтобы прерванный запуск можно было дособрать
            read.extend(src for src, _ in batch)
            return True

        # 4. финальный разбор: LLM, проверка аудитории, био. Если после всех проверок людей
        #    меньше нужного, а в очереди есть чаты — дочитываем ещё волну и повторяем
        judge = LLMJudge(store, profile, params, log) if use_llm else None
        not_members: set = set()
        # Обогащаем с запасом, но соразмерно заказу. Раньше здесь стоял max() с
        # умолчанием 150: при двух нужных людях проверялось 53 кандидата (62 с на
        # аудиторию, 89 с на био с паузами) — три четверти прогона уже ПОСЛЕ того,
        # как люди найдены. Запас втрое покрывает отсев, но не стоит минут ожидания.
        cap = max(params.people * 3, 10)
        params.audience_check_top = min(params.audience_check_top, cap)
        params.enrich_top = min(params.enrich_top, cap)

        async def final_pass() -> dict:
            await ready_audience()      # без неё нельзя отсеять своих же подписчиков
            sources = {s.chat_id: s for s in read}
            since = now - timedelta(days=params.days)
            messages = store.load_messages(list(sources), since)
            posts = store.load_posts(list(sources))
            authors = store.get_authors({m.sender_id for m in messages})
            sources, messages, junk_metrics = filter_sources(sources, messages, authors, lex,
                                                             params, store, log, quiet=True)
            prep = scoring.prepare(profile, sources, messages, posts, authors, lex, params, now,
                                   own_ids, log, embedder)
            verdicts: dict = {}
            if judge is not None and prep.cands:
                top = prep.cands[:params.llm_budget * params.llm_batch]
                verdicts = await judge.judge([(c.msg.key, c.msg.text, c.post_text) for c in top])
                log.step("Проверено LLM (из них из кеша)", f"{len(verdicts)} ({judge.cache_hits})")
            scoring.apply_verdicts(prep, verdicts, params, lex)
            log.step("Запросов после проверки", len(prep.cands))
            people, cqi = scoring.aggregate(prep, sources, params, log, exclusion)
            for c in people:
                c.kind = "hot"

            # пересечения: кто есть в нескольких чатах ниши (пишет или состоит)
            seed_ids = set(state.seeds) if state is not None else set()
            order = sorted(sources.values(), key=lambda s: -(
                (1.0 if s.chat_id in seed_ids else 0.0) + cqi.get(s.chat_id, {}).get("cqi_n", 0.0)))
            members = (await collect_members(client, order, store, params, log)
                       if params.members else {})
            product = product_matcher(profile)
            shares = interest.product_shares(messages, product)
            stats = interest.collect_stats(prep, members, sources, product)
            weights, overlap, people_by_chat = interest.chat_weights(sources, cqi, stats, seed_ids, shares)
            everyone = store.get_authors(set(stats))
            excluded = ({c.msg.sender_id for c in prep.dropped
                         if c.drop.startswith(interest.EXCLUDE_REASONS)} | set(prep.opt_out))
            warm = (interest.build_warm(stats, {c.msg.sender_id for c in people}, excluded, everyone,
                                        sources, weights, params, now, own_ids)
                    if params.warm else [])
            if warm and exclusion is not None:
                try:
                    ex = exclusion(warm)
                except Exception as e:  # noqa: BLE001
                    ex = {}
                    log.warn("исключения", f"не удалось проверить тёплых по базе рассылок: {e}")
                for c in warm:
                    if c.msg.sender_id in ex:
                        c.drop = ex[c.msg.sender_id]
                        prep.dropped.append(c)
                warm = [c for c in warm if not c.drop]
            silent = sum(1 for c in warm if not getattr(c, "msg", None) or not c.msg.msg_id)
            log.step("Тёплых (без запроса, но в нескольких чатах ниши)", len(warm))
            if warm:
                log.info("тёплые", f"из них молчунов (состоят в чатах ниши, но не пишут): {silent}")

            cands = people + warm
            cands, in_audience = await exclude_audience(client, cands, audience, client_group,
                                                        params, store, log, not_members)
            prep.dropped.extend(in_audience)
            if client is not None and cands and params.enrich_top > 0:
                await refresh_access(client, [c for c in cands if c.msg.msg_id], params, store, log)
                # Внутри лимита должны оказаться сильнейшие, а не первые попавшиеся:
                # ранжирование идёт ниже, поэтому сортируем по предварительной оценке
                # запроса — у «тёплых» её нет, они и так уходят в хвост.
                best = sorted(cands, key=lambda c: -(getattr(c, "pqi", 0) or 0))
                top_authors = [c.author for c in best if c.author and c.author.username]
                await enrich_authors(client, top_authors, params, store, log)
            scoring.finalize([c for c in cands if c.kind == "hot"], lex, params, now)
            ranked, sellers = interest.score_all(cands, stats, weights, sources, lex, params, now)
            prep.dropped.extend(sellers)
            log.step("Отсеяно похожих на продавцов (по рекламе, LLM, био)", len(sellers))
            scoring.describe_people(ranked, messages, prep.cands, sources)
            if params.min_confirmed_memberships:
                qualified = [c for c in ranked if c.kind == "hot" or c.confirmed_memberships >= params.min_confirmed_memberships]
                log.info("отбор", f"минимум подтверждённых сообществ {params.min_confirmed_memberships}: "
                         f"прошли {len(qualified)} из {len(ranked)}")
                ranked = qualified
            all_u = [c for c in ranked if c.author and c.author.username]
            no_u = [c for c in ranked if not (c.author and c.author.username) and c.eligible
                    and c.interest >= params.min_interest]
            result = [c for c in all_u if c.eligible and c.interest >= params.min_interest
                      and (not params.radar_continuous or c.msg.sender_id not in sent_ids)][:params.people]
            taken = {id(c) for c in result}
            reserve = [c for c in all_u if id(c) not in taken][:params.reserve] if params.reserve else []
            n_hot = sum(1 for c in result if c.kind == "hot")
            log.info("сообщения", f"прочитано {len(messages)} сообщений в {len(sources)} чатах; "
                                  f"людей после всех проверок: {len(result)} из {params.people} "
                                  f"(с запросом {n_hot}, тёплых {len(result) - n_hot})")
            if not result and ranked:
                # Разбор прогона массажа в Москве занял полчаса ровно потому, что здесь
                # ничего не писалось: в логе «подходящих людей 4», а на выходе ноль, без
                # единой причины. Теперь видно, на чём именно отвалились кандидаты.
                no_name = sum(1 for c in ranked if not (c.author and c.author.username))
                not_elig = sum(1 for c in ranked if (c.author and c.author.username) and not c.eligible)
                low = [c for c in all_u if c.eligible and c.interest < params.min_interest]
                log.warn("отбор", f"ни один из {len(ranked)} кандидатов не отдан: "
                                  f"без имени {no_name}, не подходят по проверкам {not_elig}, "
                                  f"интерес ниже {params.min_interest:g} — {len(low)}")
                for c in sorted(all_u, key=lambda x: -x.interest)[:5]:
                    why = ("нет имени" if not (c.author and c.author.username)
                           else "не прошёл проверки" if not c.eligible
                           else f"интерес {c.interest:.1f} ниже порога" if c.interest < params.min_interest
                           else "отдан")
                    text = " ".join(str(getattr(c.msg, "text", "") or "").split())[:70]
                    log.info("отбор", f"  @{(c.author.username if c.author else '—')}: {why}; «{text}»")
            chat_info = {sid: {"weight": weights.get(sid, 0.0), "overlap": overlap.get(sid, 0.0),
                               "product_share": shares.get(sid),
                               "members": len(members.get(sid, ())), "people": len(people_by_chat.get(sid, ()))}
                         for sid in sources}
            return {"result": result, "reserve": reserve, "no_u": no_u, "prep": prep, "cqi": cqi,
                    "junk": junk_metrics, "sources": sources, "messages": messages, "authors": authors,
                    "chat_info": chat_info, "pairs": interest.chat_pairs(people_by_chat, sources)}

        sent_ids: set = set()            # кому уже отдали через on_found
        cached: dict = {"final": None, "read": -1}
        checked = 0

        async def checked_pass() -> dict:
            """Полный разбор по тому, что прочитано; тот же результат не считаем дважды."""
            if cached["final"] is None or cached["read"] != len(read):
                cached["final"], cached["read"] = await final_pass(), len(read)
            return cached["final"]

        async def vet_before_handover(fresh: list) -> list:
            """Последняя проверка перед отдачей: не продавец ли это.

            LLM размечает роль только у верхушки списка (llm_budget × llm_batch), потому что
            проверять все тысячи кандидатов дорого. Но отдаём мы не верхушку: при низком
            пороге интереса наверх всплывает и хвост. Так шиномонтажнику ушёл коллега с
            цитатой «у меня тоже есть итальянский балансир» — интерес 0.3, в верхушку он не
            попал и проверку миновал. Отдаваемых единицы, поэтому проверить их поимённо дёшево.
            """
            if judge is None or not fresh:
                if params.goal and fresh:
                    log.info("отдача", f"цель не проверена: отсеяно {len(fresh)}")
                    return []
                return fresh
            # у судьи свой кеш: уже проверенных он не спросит у нейросети повторно
            extra = await judge.judge([(c.msg.key, c.msg.text, c.post_text) for c in fresh])
            kept = []
            for c in fresh:
                v = extra.get(c.msg.key)
                if not goal_qualified(v, params):
                    log.info("отдача", "отсеян кандидат: цель не подтверждена смысловой проверкой")
                    continue
                if v is not None and getattr(v, "role", "") == "seller":
                    who = getattr(getattr(c, "author", None), "username", None) or c.msg.sender_id
                    log.info("отдача", f"не отдаём @{who}: продавец той же услуги (LLM), "
                                       f"интерес {getattr(c, 'interest', 0):.1f}")
                    continue
                kept.append(c)
            return kept

        async def hand_over(final: dict) -> None:
            """Отдаёт вызывающему тех, кто прошёл все проверки и ещё не был отдан."""
            fresh = [c for c in final["result"] if c.msg.sender_id not in sent_ids]
            fresh = await vet_before_handover(fresh)
            if not fresh:
                return
            sent_ids.update(c.msg.sender_id for c in fresh)
            if params.radar_continuous:
                for sid in {c.msg.source_id for c in fresh}:
                    store.save_seed(params.cache_identity, sid, 1.0, 0)
                    store.mark_productive(sid)
            log.info("отдача", f"найден(о) {len(fresh)}: отдаём сразу, всего отдано {len(sent_ids)} "
                               f"из {params.people}")
            on_found(fresh)

        while await read_next_wave():
            await ready_audience()      # к этому моменту она уже собралась фоном
            have = count_now(read)
            log.info("сбор", f"прочитано источников: {len(read)}, подходящих людей: {have} "
                             f"(нужно {params.people}, с запасом {goal}), раундов поиска: "
                             f"{state.round}")
            if on_found is not None and (have > checked or params.radar_continuous):
                # по правилам кто-то уже подходит: проверяем по-настоящему и отдаём сразу
                checked = have
                await hand_over(await checked_pass())
                if not params.radar_continuous and len(sent_ids) >= params.people:
                    break
            if have >= goal and on_found is None:
                break

        final = await checked_pass()
        rounds = 0
        while len(final["result"]) < params.people and rounds < params.topup_rounds and not stop["v"]:
            if not await read_next_wave():
                break
            rounds += 1
            log.info("сбор", f"после финальных проверок не хватает людей — дочитали волну {rounds}")
            final = await checked_pass()
            if on_found is not None:
                await hand_over(final)

        # статусы источников: мусор по содержимому, непрочитанные из очереди
        filter_sources({s.chat_id: s for s in read}, final["messages"], final["authors"], lex,
                       params, store, log)
        for src, _ in queue[pos:]:
            src.status, src.reason = "rejected", "не понадобился: нужное число людей уже найдено"
        log.step("Источников найдено", len(report))
        log.step("Раундов поиска", state.round if state is not None else 0)
        log.step("Источников прочитано", len(read))
        if pos < len(queue):
            log.info("сбор", f"остановились на {len(read)} из {len(queue)} источников: людей достаточно")
        elif len(final["result"]) < params.people and not params.offline:
            log.warn("сбор", f"поиск исчерпан за {state.round} раундов, а нужное число людей не набрано. "
                             "Расширьте окно (--days), уточните бриф или увеличьте "
                             "--max-rounds")
        for src in report:
            store.save_decision(params.cache_identity, src)

        result, reserve, no_u = final["result"], final["reserve"], final["no_u"]
        if on_found is not None:
            await hand_over(final)
        if not params.offline:
            from collections import Counter
            per_src = Counter(c.msg.source_id for c in result)
            for sid, n in per_src.items():
                store.save_seed(params.cache_identity, sid, float(n), 0)   # «дал людей» — лучшее зерно
                store.mark_productive(sid)                          # и кандидат в общий каталог
            if per_src:
                log.info("источники", f"зёрна для следующих запусков: {len(per_src)} чатов, давших людей")
        prep, cqi, junk_metrics = final["prep"], final["cqi"], final["junk"]

        log.step("Людей в результате", f"{len(result)} из {params.people}")
        if reserve:
            log.step("В запасе (ниже порога или сверх нормы)", len(reserve))
        log.step("Без username (отдельный лист)", len(no_u))
        tiers = {t: sum(1 for c in result if c.tier == t) for t in "ABC"}
        log.step("Уровни A / B / C", f"{tiers['A']} / {tiers['B']} / {tiers['C']}")
        if use_llm:
            log.step("Вызовов LLM (по провайдерам)", f"{llm_usage()} (запросов {judge.calls if judge else 0}"
                                                    f" на проверку, бюджет {params.llm_budget})")
        if len(result) < params.people:
            log.warn("итог", f"нашлось {len(result)} из {params.people} нужных людей")
        if on_people is not None:
            on_people(result + reserve)
        if on_sources is not None:
            on_sources(report)
        log.info("отчёт", f"сохраняю {out_path}")
        path = write_report(out_path, result, no_u, prep.dropped, report, cqi, profile, params, log,
                            junk_metrics, reserve, final["chat_info"], final["pairs"])
        log.info("готово", f"{path}: {len(result)} из {params.people} человек, уровни A/B/C = "
                           f"{tiers['A']}/{tiers['B']}/{tiers['C']}")
        store.finish_run(run_id, path, dict(log.funnel))
        return path
    except Exception as e:
        log.error("ошибка", str(e))
        raise
    finally:
        if deadline is not None:
            deadline.cancel()
        # Не выпускаем аккаунт и SQLite раньше задач, использующих их в фоне.
        pending = [task for task in (index_task, audience_task) if task is not None]
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if sigint_installed:
            try:
                loop.remove_signal_handler(signal.SIGINT)
            except Exception:  # noqa: BLE001
                pass
        if own_client and client is not None:
            await client.disconnect()
            # кеш сессии (ключи доступа к людям и чатам) — обратно в базу проекта: при следующем
            # старте get_session_files() перезаписывает файл сессии копией из базы
            try:
                from config import SESSIONS_DIR
                from data.db import sync_session_to_db
                sync_session_to_db(getattr(client, "_smart_session_name", ""), SESSIONS_DIR)
            except Exception as e:  # noqa: BLE001
                log.warn("сессия", f"не удалось сохранить сессию в базу: {str(e)[:120]}")
        store.close()
        log.close()


def parse_args(argv=None) -> Params:
    p = argparse.ArgumentParser(prog="python -m parsing.smart",
                                description="Умный парсинг людей по каналу клиента → Excel")
    p.add_argument("--channel", required=True, help="канал клиента: @name или ссылка t.me/name")
    p.add_argument("--brief", default="", help="бриф: текст или путь к .txt")
    p.add_argument("--days", type=int, default=14, help="окно свежести, дней (14)")
    p.add_argument("--people", type=int, default=100,
                   help="сколько людей нужно найти (100): чаты читаются, пока не наберётся")
    p.add_argument("--wave", type=int, default=5, help="источников за одну волну чтения (5)")
    p.add_argument("--queries", type=int, default=50,
                   help="сколько поисковых запросов генерирует нейросеть за раз (50)")
    p.add_argument("--per-round", type=int, default=10, help="запросов в одном раунде поиска (10)")
    p.add_argument("--max-rounds", type=int, default=12, help="предел раундов поиска (12)")
    p.add_argument("--source-cap", type=int, default=60, help="предел источников на запуск (60)")
    p.add_argument("--min-pqi", type=float, default=0.0,
                   help="порог по PQI запроса (по умолчанию нет); людей по нему можно отсечь")
    p.add_argument("--min-interest", type=float, default=20.0,
                   help="порог по итоговому «Интересу» 0–100 (20; 0 — без порога)")
    p.add_argument("--source", choices=["youtube", "web", "title"], default="youtube",
                   help="где искать чаты: youtube — по обучающим видео (по умолчанию), web — по статьям, "
                        "title — по названиям в Telegram, как раньше")
    p.add_argument("--title-search", action="store_true", help="то же, что --source title")
    p.add_argument("--full-read", action="store_true",
                   help="читать чаты целиком, а не точечно по словам товара и фразам покупателя")
    p.add_argument("--no-validate", action="store_true",
                   help="не проверять слова товара и фразы поиском Telegram")
    p.add_argument("--no-warm", action="store_true",
                   help="не брать «тёплых» (без запроса, но активных в нескольких чатах ниши)")
    p.add_argument("--lang", default="ru", help="языки чатов через запятую (ru)")
    p.add_argument("--no-linked-chats", action="store_true",
                   help="не раскрывать привязанные чаты каналов (по умолчанию раскрываем: "
                        "в канале пишет автор, а люди — в его чате)")
    p.add_argument("--min-seeds", type=int, default=5,
                   help="сколько хороших чатов-зёрен найти поиском, прежде чем идти по графу (5)")
    p.add_argument("--graph-depth", type=int, default=2, help="ступеней графа от зёрен (2)")
    p.add_argument("--no-members", action="store_true",
                   help="не брать списки участников чатов (пересечения только по тем, кто пишет)")
    p.add_argument("--no-graph", action="store_true",
                   help="не искать новые чаты по пересылкам, ссылкам и похожим каналам")
    p.add_argument("--no-message-search", action="store_true",
                   help="не искать фразы покупателя по сообщениям публичных чатов")
    p.add_argument("--msgs-per-source", type=int, default=500)
    p.add_argument("--llm-budget", type=int, default=25, help="максимум вызовов LLM (25)")
    p.add_argument("--no-llm", action="store_true", help="только правила, без LLM")
    p.add_argument("--llm-chain", default="",
                   help='провайдеры LLM по порядку: "openrouter:модель,groq:модель" '
                        "(по умолчанию бесплатные: LLM_FAST из .env → Groq)")
    p.add_argument("--embeddings", action="store_true",
                   help="добавить локальные эмбеддинги (нужен sentence-transformers)")
    p.add_argument("--enrich-top", type=int, default=150, help="скольким авторам запросить био")
    p.add_argument("--session", default=os.getenv("SMART_SESSION", ""),
                   help="имя сессии читающего аккаунта (или SMART_SESSION в .env)")
    p.add_argument("--out", default="", help="путь к xlsx")
    p.add_argument("--offline", action="store_true", help="пересчёт по собранному, без Telegram")
    p.add_argument("--max-minutes", type=float, default=45.0,
                   help="лимит времени, мин (45): по истечении отчёт собирается по найденному; 0 — без лимита")
    p.add_argument("--finish", action="store_true",
                   help="дособрать отчёт по уже прочитанным чатам (после остановки): без поиска, "
                        "но с проверками и био из Telegram")
    p.add_argument("--rebuild-profile", action="store_true", help="пересобрать профиль клиента")
    p.add_argument("--reset-seeds", action="store_true",
                   help="забыть сохранённые зёрна клиента и начать с поиска (если прошлые запуски "
                        "сохранили не те чаты)")
    p.add_argument("--no-contacted-check", action="store_true",
                   help="не исключать тех, кому уже писали")
    a = p.parse_args(argv)
    return Params(channel=a.channel, brief=a.brief, days=a.days, people=a.people, wave=a.wave,
                  source_cap=a.source_cap, min_pqi=a.min_pqi, min_interest=a.min_interest, warm=not a.no_warm, search_messages=not a.no_message_search,
                  languages=a.lang, graph=not a.no_graph, linked_chats=not a.no_linked_chats, members=not a.no_members, min_seeds=a.min_seeds, graph_depth=a.graph_depth,
                  queries_target=a.queries, queries_per_round=a.per_round, max_rounds=a.max_rounds,
                  msgs_per_source=a.msgs_per_source,
                  llm_budget=a.llm_budget, no_llm=a.no_llm, llm_chain=a.llm_chain, embeddings=a.embeddings,
                  enrich_top=a.enrich_top, session=a.session, out=a.out,
                  offline=a.offline, finish=a.finish, max_minutes=a.max_minutes, rebuild_profile=a.rebuild_profile, reset_seeds=a.reset_seeds,
                  check_contacted=not a.no_contacted_check, targeted=not a.full_read,
                  validate=not a.no_validate, web_search=not a.title_search and a.source != "title",
                  source=a.source if a.source != "title" else "youtube")


def main(argv=None) -> int:
    params = parse_args(argv)
    try:
        path = asyncio.run(run_smart_parse(params))
    except KeyboardInterrupt:
        print("\nОстановлено.")
        return 130
    except Exception as e:  # noqa: BLE001
        print(f"\nОшибка: {e}", file=sys.stderr)
        return 1
    print(f"\nГотово: {path}")
    return 0
