"""
data/miniapp_store.py — хранилище Mini App «Клиент в один клик».

Покупатель (Telegram-пользователь, открывший Mini App), его баланс сообщений,
кампании и платежи. Таблицы живут в той же data/database.db, что и рассылки
(sends) и диалоги (inbox_*). Покупатель видит только свои диалоги: связь идёт
через sends.job_id его кампаний (inbox_conversations.first_send_id → sends.id).

Баланс меняется только атомарными UPDATE … WHERE balance >= n, чтобы два
одновременных запуска не ушли в минус.
"""
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from time import time as _search_clock

from data.db import DB_PATH


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_store() -> None:
    """Создаёт таблицы Mini App. Безопасно вызывать повторно."""
    with _conn() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS mini_search_goals (
                tg_id INTEGER NOT NULL,
                project TEXT NOT NULL,
                project_kind TEXT NOT NULL,
                goal TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(tg_id, project, project_kind)
            );
            CREATE TABLE IF NOT EXISTS mini_search_feedback (
                search_id INTEGER NOT NULL,
                result_key TEXT NOT NULL,
                suitable INTEGER NOT NULL,
                reason TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(search_id,result_key)
            );
            CREATE TABLE IF NOT EXISTS mini_search_events (
                search_id INTEGER NOT NULL,
                event TEXT NOT NULL,
                at TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS ix_mini_search_events_lookup ON mini_search_events(search_id,event);
            CREATE TABLE IF NOT EXISTS mini_users (
                tg_id         INTEGER PRIMARY KEY,
                username      TEXT,
                first_name    TEXT,
                last_name     TEXT,
                balance       INTEGER NOT NULL DEFAULT 0,
                gift_claimed  INTEGER NOT NULL DEFAULT 0,
                created_at    TEXT NOT NULL,
                last_seen_at  TEXT
            );

            CREATE TABLE IF NOT EXISTS mini_campaigns (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id        INTEGER NOT NULL,
                job_id       TEXT,
                text         TEXT NOT NULL,
                total        INTEGER NOT NULL,
                reserved     INTEGER NOT NULL,
                sent         INTEGER NOT NULL DEFAULT 0,
                failed       INTEGER NOT NULL DEFAULT 0,
                status       TEXT NOT NULL DEFAULT 'running',  -- running | done | stopped | failed
                created_at   TEXT NOT NULL,
                finished_at  TEXT
            );
            CREATE INDEX IF NOT EXISTS ix_mini_camp_user ON mini_campaigns(tg_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS ix_mini_camp_job  ON mini_campaigns(job_id);

            CREATE TABLE IF NOT EXISTS mini_payments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id       INTEGER NOT NULL,
                pack_id     TEXT NOT NULL,
                messages    INTEGER NOT NULL,
                amount      INTEGER NOT NULL,
                currency    TEXT NOT NULL,
                method      TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',   -- pending | paid | failed
                payload     TEXT NOT NULL UNIQUE,
                charge_id   TEXT,
                created_at  TEXT NOT NULL,
                paid_at     TEXT
            );
            CREATE INDEX IF NOT EXISTS ix_mini_pay_user ON mini_payments(tg_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS mini_state (
                key   TEXT PRIMARY KEY,
                value TEXT
            );

            -- клиенты покупателя: люди, которых нашёл умный парсинг по его каналу или нише
            CREATE TABLE IF NOT EXISTS mini_leads (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id       INTEGER NOT NULL,
                username    TEXT NOT NULL,                  -- без @, в нижнем регистре
                user_id     INTEGER,
                name        TEXT,
                tier        TEXT,                           -- A | B | C: насколько горячий
                interest    REAL NOT NULL DEFAULT 0,
                why         TEXT,
                status      TEXT NOT NULL DEFAULT 'new',    -- new | sent | failed
                created_at  TEXT NOT NULL,
                UNIQUE (tg_id, username)
            );
            CREATE INDEX IF NOT EXISTS ix_mini_leads_user ON mini_leads(tg_id, status);

            -- нажатия на большую кнопку: каждое нажатие = одно сообщение одному человеку
            CREATE TABLE IF NOT EXISTS mini_taps (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id       INTEGER NOT NULL,
                status      TEXT NOT NULL DEFAULT 'queued',   -- queued | sending | sent | failed
                target      TEXT,
                account     TEXT,
                error       TEXT,
                created_at  TEXT NOT NULL,
                done_at     TEXT
            );
            CREATE INDEX IF NOT EXISTS ix_mini_taps_user ON mini_taps(tg_id, status);
            CREATE INDEX IF NOT EXISTS ix_mini_taps_queue ON mini_taps(status, id);

            CREATE TABLE IF NOT EXISTS mini_searches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                project TEXT NOT NULL,
                project_kind TEXT NOT NULL,
                filters TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                items TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                ready_at REAL,
                remaining_seconds REAL,
                deadline_at REAL
            );
            CREATE INDEX IF NOT EXISTS ix_mini_searches_user ON mini_searches(tg_id, id DESC);
            CREATE INDEX IF NOT EXISTS ix_mini_searches_pending ON mini_searches(tg_id, id)
                WHERE status IN ('queued','running');

            -- чат поддержки: покупатель пишет «поддержке», отвечает оператор через бота
            CREATE TABLE IF NOT EXISTS mini_support (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id       INTEGER NOT NULL,
                direction   TEXT NOT NULL,                -- in: покупатель → поддержка | out: поддержка → покупателю
                text        TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                delivered   INTEGER NOT NULL DEFAULT 0,   -- in: передано оператору
                read        INTEGER NOT NULL DEFAULT 0,   -- out: покупатель прочитал
                op_read     INTEGER NOT NULL DEFAULT 0    -- in: оператор открыл обращение или ответил
            );
            CREATE INDEX IF NOT EXISTS ix_mini_support_user ON mini_support(tg_id, id);

            -- копии сообщений покупателей у операторов: ответ (Reply) на копию находит покупателя
            CREATE TABLE IF NOT EXISTS mini_support_ops (
                op_chat_id  INTEGER NOT NULL,
                op_msg_id   INTEGER NOT NULL,
                support_id  INTEGER NOT NULL,
                PRIMARY KEY (op_chat_id, op_msg_id)
            );

            -- какие исходящие сообщения покупатель менял: ярлык «изменено» под пузырём
            CREATE TABLE IF NOT EXISTS mini_msg_edits (
                conversation_id INTEGER NOT NULL,
                tg_id           INTEGER NOT NULL,
                edited_at       TEXT NOT NULL,
                PRIMARY KEY (conversation_id, tg_id)
            );
        """)
        c.execute("BEGIN IMMEDIATE")
        search_columns = {r["name"] for r in c.execute("PRAGMA table_info(mini_searches)")}
        for column, sql_type in (("batch_id", "INTEGER"), ("ready_at", "REAL"), ("remaining_seconds", "REAL"), ("deadline_at", "REAL")):
            if column not in search_columns:
                c.execute(f"ALTER TABLE mini_searches ADD COLUMN {column} {sql_type}")
        c.execute("DROP INDEX IF EXISTS ix_mini_searches_active")
        c.execute("CREATE INDEX IF NOT EXISTS ix_mini_searches_batch ON mini_searches(tg_id,batch_id)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_mini_searches_ready ON mini_searches(ready_at,id) WHERE status='queued'")
        c.commit()
        have = {r["name"] for r in c.execute("PRAGMA table_info(mini_users)")}
        for col, kind in (("channel", "TEXT"), ("offer_text", "TEXT"), ("channel_status", "TEXT"),
                          ("channel_error", "TEXT"), ("channel_kind", "TEXT"),
                          ("parse_status", "TEXT"), ("parse_queued_at", "TEXT"),
                          ("parse_finished_at", "TEXT"), ("parse_runs", "INTEGER NOT NULL DEFAULT 0"),
                          ("lang", "TEXT"),
                          # ── воронка покупателя ──────────────────────────────────
                          # Считаем по событиям, а не запросом на лету: нажатий и платежей
                          # со временем станет много, а смотреть эти цифры нужно часто.
                          ("taps_total", "INTEGER NOT NULL DEFAULT 0"),       # всего нажатий
                          ("free_spent", "INTEGER NOT NULL DEFAULT 0"),       # из них подарочными
                          ("first_purchase", "INTEGER NOT NULL DEFAULT 0"),   # 0/1 — дошёл ли до оплаты
                          ("first_purchase_at", "TEXT"),
                          ("purchases_count", "INTEGER NOT NULL DEFAULT 0"),
                          ("packs_bought", "TEXT"),                           # JSON: сколько раз взят каждый пакет
                          ("first_sent_at", "TEXT"),                          # первое дошедшее сообщение
                          # Среднее держим как сумму и счётчик: так его можно обновлять
                          # по одному событию, не перечитывая всю историю.
                          ("send_time_total_s", "REAL NOT NULL DEFAULT 0"),
                          ("send_time_n", "INTEGER NOT NULL DEFAULT 0"),
                          ("sessions_count", "INTEGER NOT NULL DEFAULT 0"),
                          ("session_total_s", "REAL NOT NULL DEFAULT 0"),
                          ("session_open_at", "TEXT"),                        # текущая незакрытая сессия
                          ("session_ping_at", "TEXT"),                        # последний признак жизни
                          # Ответы: сколько людей откликнулось и сколько реплик всего.
                          # Первое — мера качества лидов и текста, второе — глубины диалогов.
                          ("replied_leads", "INTEGER NOT NULL DEFAULT 0"),
                          ("replies_total", "INTEGER NOT NULL DEFAULT 0")):
            if col not in have:
                c.execute(f"ALTER TABLE mini_users ADD COLUMN {col} {kind}")
        if "op_read" not in {r["name"] for r in c.execute("PRAGMA table_info(mini_support)")}:
            c.execute("ALTER TABLE mini_support ADD COLUMN op_read INTEGER NOT NULL DEFAULT 0")
            c.execute("UPDATE mini_support SET op_read=1")        # всё, что было до появления панели, уже прочитано
        if "terms_url" not in {r["name"] for r in c.execute("PRAGMA table_info(mini_payments)")}:
            c.execute("ALTER TABLE mini_payments ADD COLUMN terms_url TEXT")
        # Человек найден, но отправить некем: отмечаем момент, когда воркер уткнулся в пустой пул.
        # Только в этом случае покупателю предлагается забрать попытку — обычный поиск человека
        # идёт как шёл, без кнопок, иначе мы бы дёргали его на каждом нажатии.
        have_taps = {r["name"] for r in c.execute("PRAGMA table_info(mini_taps)")}
        if "stalled_at" not in have_taps:
            c.execute("ALTER TABLE mini_taps ADD COLUMN stalled_at TEXT")
        if "selected_lead_id" not in have_taps:
            c.execute("ALTER TABLE mini_taps ADD COLUMN selected_lead_id INTEGER")
        if "message_text" not in have_taps:
            c.execute("ALTER TABLE mini_taps ADD COLUMN message_text TEXT")
        if "balance_debit" not in have_taps:
            c.execute("ALTER TABLE mini_taps ADD COLUMN balance_debit INTEGER NOT NULL DEFAULT 1")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_mini_taps_selected ON mini_taps(selected_lead_id)"
                  " WHERE status IN ('queued','sending','sent') AND selected_lead_id IS NOT NULL")
        if "channel_brief" not in have:
            c.execute("ALTER TABLE mini_users ADD COLUMN channel_brief TEXT")
        # Отметка на лиде нужна, чтобы второй и третий ответ того же человека не считались
        # новым откликом: иначе один разговорчивый лид выглядел бы как трое заинтересованных.
        have_l = {r["name"] for r in c.execute("PRAGMA table_info(mini_leads)")}
        for col, kind in (("replied", "INTEGER NOT NULL DEFAULT 0"), ("replied_at", "TEXT")):
            if col not in have_l:
                c.execute(f"ALTER TABLE mini_leads ADD COLUMN {col} {kind}")


# ──────────────────────────────────────────────────────────────────────────
#  Покупатели и баланс
# ──────────────────────────────────────────────────────────────────────────

def upsert_user(tg_id: int, *, username: str | None, first_name: str | None,
                last_name: str | None) -> dict:
    now = _now()
    with _conn() as c:
        c.execute(
            "INSERT INTO mini_users (tg_id, username, first_name, last_name, created_at, last_seen_at)"
            " VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(tg_id) DO UPDATE SET username=excluded.username,"
            "  first_name=excluded.first_name, last_name=excluded.last_name,"
            "  last_seen_at=excluded.last_seen_at",
            (tg_id, username, first_name, last_name, now, now))
        return dict(c.execute("SELECT * FROM mini_users WHERE tg_id=?", (tg_id,)).fetchone())


def get_user(tg_id: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM mini_users WHERE tg_id=?", (tg_id,)).fetchone()
        return dict(row) if row else None


def set_lang(tg_id: int, lang: str) -> None:
    """Язык интерфейса покупателя: ru или en. Пока не выбран, поле пустое."""
    with _conn() as c:
        c.execute("UPDATE mini_users SET lang=? WHERE tg_id=?", (lang, tg_id))


def claim_gift(tg_id: int, amount: int) -> bool:
    """Начисляет подарок один раз на человека. False — подарок уже получен."""
    with _conn() as c:
        cur = c.execute(
            "UPDATE mini_users SET balance=balance+?, gift_claimed=1"
            " WHERE tg_id=? AND gift_claimed=0", (amount, tg_id))
        return cur.rowcount > 0


def reserve(tg_id: int, n: int) -> bool:
    """Списывает n сообщений, если на балансе хватает. False — не хватает."""
    if n <= 0:
        return True
    with _conn() as c:
        cur = c.execute(
            "UPDATE mini_users SET balance=balance-? WHERE tg_id=? AND balance>=?",
            (n, tg_id, n))
        return cur.rowcount > 0


def credit(tg_id: int, n: int) -> None:
    if n <= 0:
        return
    with _conn() as c:
        c.execute("UPDATE mini_users SET balance=balance+? WHERE tg_id=?", (n, tg_id))


# ──────────────────────────────────────────────────────────────────────────
#  Канал покупателя и текст рассылки
# ──────────────────────────────────────────────────────────────────────────

def set_channel_building(tg_id: int, channel: str, kind: str = "channel", brief: str = "") -> None:
    """channel — имя канала (kind 'channel') либо описание продукта или ниши (kind 'topic')."""
    with _conn() as c:
        same = c.execute("SELECT 1 FROM mini_users WHERE tg_id=? AND channel=? AND channel_kind=?",
                         (tg_id, channel, kind)).fetchone() is not None
        c.execute("UPDATE mini_users SET channel=?, channel_kind=?, channel_status='building',"
                  " channel_error=NULL, offer_text=NULL, channel_brief=? WHERE tg_id=?", (channel, kind, brief, tg_id))
        if not same:    # другой канал или ниша: прежние клиенты и поиск не подходят
            c.execute("DELETE FROM mini_leads WHERE tg_id=? AND status='new'", (tg_id,))
            c.execute("UPDATE mini_users SET parse_status=NULL, parse_runs=0, parse_finished_at=NULL WHERE tg_id=?",
                      (tg_id,))


def set_channel_ready(tg_id: int, text: str) -> None:
    with _conn() as c:
        c.execute("UPDATE mini_users SET channel_status='ready', channel_error=NULL, offer_text=? WHERE tg_id=?",
                  (text, tg_id))


def set_channel_failed(tg_id: int, error: str) -> None:
    with _conn() as c:
        c.execute("UPDATE mini_users SET channel_status='failed', channel_error=? WHERE tg_id=?",
                  (error[:300], tg_id))


def set_offer_text(tg_id: int, text: str) -> None:
    with _conn() as c:
        c.execute("UPDATE mini_users SET offer_text=? WHERE tg_id=?", (text, tg_id))


def building_channels() -> list[dict]:
    """Покупатели, у которых канал читался в момент остановки сервиса: их надо запустить заново.

    Пустой статус считаем тем же «читаем»: именно так его показывает мини-апп
    (channel_status or "building"), и если сервер думает иначе, покупатель смотрит
    на вечный спиннер, за которым никто не работает.
    """
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT tg_id, channel, channel_kind, channel_brief FROM mini_users"
            " WHERE channel IS NOT NULL AND (channel_status='building' OR channel_status IS NULL)")]


# ──────────────────────────────────────────────────────────────────────────
#  Умный парсинг под канал или нишу покупателя и его клиенты
# ──────────────────────────────────────────────────────────────────────────

def next_search() -> int | None:
    """Покупатель, у которого нажатий больше, чем найденных людей: для него ищем следующих.

    Поиск запускается только нажатием: нажатие без готового человека — это человек, которого надо найти."""
    with _conn() as c:
        row = c.execute(
            "SELECT u.tg_id FROM mini_users u WHERE u.channel_status='ready'"
            " AND (SELECT COUNT(*) FROM mini_taps t WHERE t.tg_id=u.tg_id AND t.status='queued' AND t.selected_lead_id IS NULL)"
            "   > (SELECT COUNT(*) FROM mini_leads l WHERE l.tg_id=u.tg_id AND l.status='new')"
            " ORDER BY (SELECT MIN(t.id) FROM mini_taps t WHERE t.tg_id=u.tg_id AND t.status='queued' AND t.selected_lead_id IS NULL)"
            " LIMIT 1").fetchone()
        return int(row["tg_id"]) if row else None


def next_prewarm(min_leads: int) -> int | None:
    """Покупатель, которому стоит найти человека ЗАРАНЕЕ, пока он не нажал.

    Первый поиск по новому каналу — самый долгий: надо построить профиль, найти чаты,
    прочитать их. Если ждать нажатия, покупатель смотрит на спиннер несколько минут и
    уходит. Но между вводом канала и первым нажатием он читает и правит текст рассылки —
    это свободное время, за которое человек успевает найтись.

    Берём того, у кого канал готов, нажатий нет (иначе им займётся next_search) и
    свободных людей меньше min_leads. Когда запас наберётся, условие перестанет
    выполняться само.
    """
    with _conn() as c:
        row = c.execute(
            "SELECT u.tg_id FROM mini_users u WHERE u.channel_status='ready'"
            " AND (SELECT COUNT(*) FROM mini_taps t WHERE t.tg_id=u.tg_id AND t.status='queued') = 0"
            " AND (SELECT COUNT(*) FROM mini_leads l WHERE l.tg_id=u.tg_id AND l.status='new') < ?"
            " ORDER BY u.tg_id LIMIT 1", (min_leads,)).fetchone()
        return int(row["tg_id"]) if row else None


def search_need(tg_id: int) -> int:
    """Сколько людей ещё надо найти: ждущих нажатий минус уже найденные и не тронутые."""
    with _conn() as c:
        row = c.execute(
            "SELECT (SELECT COUNT(*) FROM mini_taps WHERE tg_id=? AND status='queued' AND selected_lead_id IS NULL)"
            " - (SELECT COUNT(*) FROM mini_leads WHERE tg_id=? AND status='new') n", (tg_id, tg_id)).fetchone()
        return max(0, int(row["n"]))


def parse_set(tg_id: int, status: str | None) -> None:
    """Состояние поиска для экрана: running — ищем человека, done/failed — последний поиск закончен."""
    with _conn() as c:
        if status == "running":
            c.execute("UPDATE mini_users SET parse_status='running', parse_queued_at=? WHERE tg_id=?", (_now(), tg_id))
        else:
            c.execute("UPDATE mini_users SET parse_status=?, parse_finished_at=?, parse_runs=parse_runs+1 WHERE tg_id=?",
                      (status, _now(), tg_id))


def parse_recover() -> int:
    """После перезапуска сервиса прерванный поиск помечаем законченным: нажатие в очереди запустит его снова."""
    with _conn() as c:
        return c.execute("UPDATE mini_users SET parse_status='failed' WHERE parse_status='running'").rowcount


def known_leads(tg_id: int) -> set[str]:
    """Все люди, которых уже находили для покупателя (кому писали и кому не получилось)."""
    with _conn() as c:
        return {r["username"] for r in c.execute("SELECT username FROM mini_leads WHERE tg_id=?", (tg_id,))}


def add_leads(tg_id: int, leads: list[dict]) -> int:
    """Новые клиенты покупателя; кто уже есть в списке, не дублируется. Возвращает, сколько добавлено."""
    n = 0
    with _conn() as c:
        for ld in leads:
            uname = (ld.get("username") or "").strip().lstrip("@").lower()
            if not uname:
                continue
            cur = c.execute(
                "INSERT OR IGNORE INTO mini_leads (tg_id, username, user_id, name, tier, interest, why, created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (tg_id, uname, ld.get("user_id"), ld.get("name"), ld.get("tier"),
                 float(ld.get("interest") or 0), (ld.get("why") or "")[:300], _now()))
            n += cur.rowcount
    return n


def leads_new(tg_id: int) -> int:
    with _conn() as c:
        row = c.execute("SELECT COUNT(*) n FROM mini_leads WHERE tg_id=? AND status='new'", (tg_id,)).fetchone()
        return int(row["n"])


def next_lead(tg_id: int) -> dict | None:
    """Самый горячий из ещё не тронутых клиентов покупателя (уровень A, потом B, потом C)."""
    with _conn() as c:
        row = c.execute("SELECT * FROM mini_leads WHERE tg_id=? AND status='new'"
                        " ORDER BY COALESCE(tier,'C'), interest DESC, id LIMIT 1", (tg_id,)).fetchone()
        return dict(row) if row else None


def mark_lead(lead_id: int, status: str) -> None:
    with _conn() as c:
        c.execute("UPDATE mini_leads SET status=? WHERE id=?", (status, lead_id))


def _search_goal(c, tg_id: int) -> str:
    row = c.execute("SELECT g.goal FROM mini_search_goals g JOIN mini_users u ON g.tg_id=u.tg_id"
                    " AND g.project=u.channel AND g.project_kind=COALESCE(u.channel_kind,'channel')"
                    " WHERE u.tg_id=?", (tg_id,)).fetchone()
    return row[0] if row else ""


def get_search_goal(tg_id: int) -> str:
    with _conn() as c:
        return _search_goal(c, tg_id)


def set_search_goal(tg_id: int, goal: str) -> bool:
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM mini_searches WHERE tg_id=? AND status IN ('queued','running')", (tg_id,)).fetchone():
            return False
        return c.execute("INSERT INTO mini_search_goals(tg_id,project,project_kind,goal)"
                         " SELECT tg_id,channel,COALESCE(channel_kind,'channel'),? FROM mini_users"
                         " WHERE tg_id=? AND COALESCE(channel,'')!=''"
                         " ON CONFLICT(tg_id,project,project_kind) DO UPDATE SET goal=excluded.goal",
                         (goal.strip(), tg_id)).rowcount > 0


def set_search_setup(tg_id: int, goal: str, niche: str) -> dict | None:
    # Два поля сохраняем вместе: запуск не может прочитать половину новой настройки.
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        user = c.execute("SELECT * FROM mini_users WHERE tg_id=?", (tg_id,)).fetchone()
        if user is None or (user['channel'] and user['channel_status'] in (None, 'building')) or c.execute(
                "SELECT 1 FROM mini_searches WHERE tg_id=? AND status IN ('queued','running')", (tg_id,)).fetchone():
            return None
        if user['channel'] and (user['channel_kind'] or 'channel') == 'channel':
            project, kind = user['channel'], 'channel'
            c.execute("UPDATE mini_users SET channel_brief=? WHERE tg_id=?", (niche, tg_id))
        else:
            project, kind = niche, 'topic'
            c.execute("UPDATE mini_users SET channel=?, channel_kind='topic', channel_status='ready',"
                      " channel_error=NULL, channel_brief='' WHERE tg_id=?", (project, tg_id))
        c.execute("INSERT INTO mini_search_goals(tg_id,project,project_kind,goal) VALUES (?,?,?,?)"
                  " ON CONFLICT(tg_id,project,project_kind) DO UPDATE SET goal=excluded.goal",
                  (tg_id, project, kind, goal))
        return dict(c.execute("SELECT * FROM mini_users WHERE tg_id=?", (tg_id,)).fetchone())


def _has_search_setup(user: sqlite3.Row, goal: str) -> bool:
    niche = user['channel'] if user['channel_kind'] == 'topic' else user['channel_brief']
    return bool(goal.strip()) and len((niche or '').strip()) >= 3


def create_search(tg_id: int, kind: str, filters: dict, *, require_setup: bool = False,
                  window_seconds: int | None = None) -> int | None:
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        active = c.execute("SELECT id FROM mini_searches WHERE tg_id=? AND status IN ('queued','running')",
                           (tg_id,)).fetchone()
        if active:
            return active["id"]
        user = c.execute("SELECT channel, channel_kind, channel_brief FROM mini_users"
                         " WHERE tg_id=? AND channel_status='ready'", (tg_id,)).fetchone()
        if not user or not user["channel"]:
            return None
        goal = _search_goal(c, tg_id)
        if require_setup and not _has_search_setup(user, goal):
            return None
        filters = {**filters, "brief": user["channel_brief"] or "", "goal": goal}
        if window_seconds:
            filters['_window_seconds'] = window_seconds
        return c.execute(
            "INSERT INTO mini_searches (tg_id,kind,project,project_kind,filters,created_at,ready_at) VALUES (?,?,?,?,?,?,?)",
            (tg_id, kind, user["channel"], user["channel_kind"] or "channel",
             json.dumps(filters, ensure_ascii=False), _now(), _search_clock()),
        ).lastrowid


def create_search_batch(tg_id: int, specs: list[tuple[str, dict]], *, require_setup: bool = False,
                        window_seconds: int | None = None) -> int | None:
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        active = c.execute("SELECT COALESCE(batch_id,id) FROM mini_searches WHERE tg_id=?"
                           " AND status IN ('queued','running') ORDER BY id LIMIT 1", (tg_id,)).fetchone()
        if active:
            return active[0]
        user = c.execute("SELECT channel,channel_kind,channel_brief FROM mini_users WHERE tg_id=?"
                         " AND channel_status='ready'", (tg_id,)).fetchone()
        if not user or not user["channel"] or not specs:
            return None
        goal = _search_goal(c, tg_id)
        if require_setup and not _has_search_setup(user, goal):
            return None
        batch, ready_at = None, _search_clock()
        for kind, filters in specs:
            config = {**filters, "brief": user["channel_brief"] or "", "budget_parts": len(specs), "goal": goal}
            if window_seconds:
                config['_window_seconds'] = window_seconds
            row = c.execute("INSERT INTO mini_searches(tg_id,kind,project,project_kind,filters,created_at,batch_id,ready_at)"
                            " VALUES (?,?,?,?,?,?,?,?)", (tg_id,kind,user["channel"],user["channel_kind"] or "channel",
                                                         json.dumps(config,ensure_ascii=False),_now(),batch,ready_at))
            if batch is None:
                batch = row.lastrowid
                c.execute("UPDATE mini_searches SET batch_id=? WHERE id=?", (batch,batch))
        return batch


def get_search_batch(tg_id: int, batch: int, *, cancel: bool = False) -> list[dict] | None:
    key = "tg_id=? AND (batch_id=? OR (batch_id IS NULL AND id=?))"
    args = (tg_id,batch,batch)
    with _conn() as c:
        if cancel:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO mini_search_events(search_id,event,at)"
                      " SELECT id,'canceled',? FROM mini_searches WHERE " + key + " AND status IN ('queued','running')", (_now(), *args))
            c.execute("UPDATE mini_searches SET status='canceled' WHERE " + key + " AND status IN ('queued','running')", args)
        rows = c.execute("SELECT * FROM mini_searches WHERE " + key + " ORDER BY id", args).fetchall()
        return [_search_record(row) for row in rows] if rows else None


def _search_record(row: sqlite3.Row) -> dict:
    return {**dict(row), "filters": json.loads(row["filters"]), "items": json.loads(row["items"])}


def list_searches(tg_id: int) -> list[dict]:
    with _conn() as c:
        return [dict(row) for row in c.execute(
            "SELECT id,kind,project,project_kind,status,created_at,json_array_length(items) AS count"
            " FROM mini_searches WHERE tg_id=? ORDER BY id DESC LIMIT 50", (tg_id,))]


def get_search(tg_id: int, search_id: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM mini_searches WHERE id=? AND tg_id=?", (search_id, tg_id)).fetchone()
        return _search_record(row) if row else None


def _card_evidence(item: dict) -> dict:
    raw = item.get("evidence")
    if isinstance(raw, dict) and raw.get("kind") in ("request", "activity"):
        return {key: raw[key] for key in ("kind", "quote", "source", "at", "url", "member_chats", "active_chats", "confirmed_memberships", "target_communities", "source_url", "communities", "communities_unavailable")
                if key in raw}
    # Старые строки не отличают цитату от внутренней оценки. Восстанавливаем только явные счётчики.
    match = re.match(r"тёплый: пишет в (\d+) чатах ниши, состоит ещё в (\d+);", item.get("why") or "")
    if match:
        active, member = map(int, match.groups())
        return {"kind": "activity", "active_chats": active, "member_chats": member}
    return {}


def _search_feed_rows(c, tg_id: int, goal: str):
    return c.execute(
        "SELECT s.id,s.kind,s.items,s.filters,s.status FROM mini_searches s JOIN mini_users u ON u.tg_id=s.tg_id"
        " WHERE s.tg_id=? AND s.project=u.channel AND s.project_kind=COALESCE(u.channel_kind,'channel')"
        " AND COALESCE(json_extract(s.filters,'$.goal'),'')=?"
        " AND (s.status='done' OR (s.kind='groups' AND s.status='failed') OR (s.items!='[]')) ORDER BY s.id DESC LIMIT 100",
        (tg_id, goal),
    )


def search_export(tg_id: int, kind: str) -> list[dict]:
    """Только публичные поля опубликованных карточек своей текущей выборки."""
    result, seen = [], set()
    with _conn() as c:
        for row in _search_feed_rows(c, tg_id, _search_goal(c, tg_id)):
            if row['kind'] != kind:
                continue
            for item in json.loads(row['items']):
                if kind == 'people':
                    username = (item.get('username') or '').strip().removeprefix('@')
                else:
                    url = (item.get('url') or '').strip()
                    link = re.fullmatch(r'https://t\.me/([A-Za-z0-9_]{4,32})/?', url, re.ASCII | re.IGNORECASE)
                    username = link[1] if link else ''
                if not re.fullmatch(r'[A-Za-z0-9_]{4,32}', username) or username.lower() in seen:
                    continue
                seen.add(username.lower())
                description = item.get('description')
                exported = {'name': item.get('name') or ('Пользователь Telegram' if kind == 'people' else username),
                            'username': username, 'url': f'https://t.me/{username}',
                            'description': description.strip()[:1024] if isinstance(description, str) else ''}
                if kind != 'people':
                    exported['members'] = item.get('members')
                result.append(exported)
    return result


def search_feed(tg_id: int, *, outreach: bool = False, dialogs: bool = False, live: bool = False) -> dict:
    """Лента текущего проекта: повторный прогон не дублирует карточки."""
    feed = {kind: [] for kind in ("people", "groups", "channels")}
    seen = {kind: set() for kind in feed}
    with _conn() as c:
        goal = _search_goal(c, tg_id)
        states = {}
        if outreach:
            for lead in c.execute("SELECT lower(username) AS username,status FROM mini_leads WHERE tg_id=? AND status!='new' ORDER BY id", (tg_id,)):
                states[lead["username"]] = lead["status"]
        threads = {}
        if dialogs:
            for row in c.execute("SELECT ic.id,ic.username" + _OWNED + " WHERE m.tg_id=? ORDER BY ic.id", (tg_id,)):
                if row["username"]:
                    threads[row["username"].lstrip("@").lower()] = row["id"]
        if live:
            feed["search_active"] = bool(c.execute(
                "SELECT 1 FROM mini_searches s JOIN mini_users u ON u.tg_id=s.tg_id"
                " WHERE s.tg_id=? AND s.project=u.channel AND s.project_kind=COALESCE(u.channel_kind,'channel')"
                " AND COALESCE(json_extract(s.filters,'$.goal'),'')=?"
                " AND s.status IN ('queued','running') LIMIT 1", (tg_id, goal),
            ).fetchone())
        for row in _search_feed_rows(c, tg_id, goal):
            kind = row["kind"]
            if kind not in feed:
                continue
            if live and kind == "groups" and "group_stats" not in feed:
                feed["group_stats"] = ({"failed": True} if row["status"] == "failed" else
                                       json.loads(row["filters"]).get("_group_stats"))
            for idx, item in enumerate(json.loads(row["items"])):
                identity = item.get("username" if kind == "people" else "url", "").strip().casefold()
                if not identity or identity in seen[kind]:
                    continue
                seen[kind].add(identity)
                if kind == "people":
                    result_key = search_result_key(kind, item)
                    feedback = c.execute("SELECT suitable,reason FROM mini_search_feedback WHERE search_id=? AND result_key=?",
                                         (row["id"], result_key)).fetchone()
                    entry = {"search_id": row["id"], "id": idx, "result_key": result_key,
                             "name": item.get("name") or "Пользователь Telegram"}
                    if feedback:
                        entry["feedback"] = {"suitable": bool(feedback["suitable"]), "reason": feedback["reason"]}
                    evidence = _card_evidence(item)
                    if evidence:
                        entry["evidence"] = evidence
                    if outreach:
                        entry["outreach"] = states.get(identity, "new")
                        entry["conversation_id"] = threads.get(identity)
                    feed[kind].append(entry)
                else:
                    entry = {k: item[k] for k in ("name", "url", "members", "last_activity", "comments", "topic_score", "topic_phrase") if k in item}
                    if live:
                        key = search_result_key(kind, item)
                        entry.update(search_id=row["id"], id=idx, result_key=key)
                        feedback = c.execute("SELECT suitable,reason FROM mini_search_feedback WHERE search_id=? AND result_key=?", (row["id"], key)).fetchone()
                        if feedback:
                            entry["feedback"] = {"suitable":bool(feedback["suitable"]), "reason":feedback["reason"]}
                    feed[kind].append(entry)
    return feed


def search_result_key(kind: str, item: dict) -> str:
    import hashlib
    identity = (item.get("user_id") or item.get("username", "").casefold()) if kind == "people" else item.get("url", "").casefold()
    return hashlib.sha256(f"{kind}:{identity}".encode()).hexdigest()[:32]


def save_search_feedback(tg_id: int, search_id: int, result_key: str, suitable: bool, reason: str) -> bool:
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT kind,items FROM mini_searches WHERE id=? AND tg_id=?", (search_id, tg_id)).fetchone()
        if not row or not any(search_result_key(row["kind"], item) == result_key for item in json.loads(row["items"])):
            return False
        reason = reason.strip()[:400]
        c.execute("INSERT INTO mini_search_feedback VALUES (?,?,?,?,?) ON CONFLICT(search_id,result_key)"
                  " DO UPDATE SET suitable=excluded.suitable,reason=excluded.reason,updated_at=excluded.updated_at",
                  (search_id, result_key, int(suitable), reason, _now()))
        c.execute("INSERT INTO mini_search_events VALUES (?,'feedback',?,?)",
                  (search_id, _now(), json.dumps({"result_key": result_key, "suitable": suitable, "reason": reason}, ensure_ascii=False)))
        return True


def search_quality(tg_id: int, search_id: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT filters,items,created_at,status FROM mini_searches WHERE id=? AND tg_id=?", (search_id, tg_id)).fetchone()
        if not row:
            return None
        rated, suitable = c.execute("SELECT COUNT(*),COALESCE(SUM(suitable),0) FROM mini_search_feedback WHERE search_id=?", (search_id,)).fetchone()
        stamps = dict(c.execute("SELECT event,MIN(at) FROM mini_search_events WHERE search_id=? AND event IN ('started','first_result') GROUP BY event", (search_id,)))
        ttfl = None
        if stamps.get("started") and stamps.get("first_result"):
            ttfl = max(0, (datetime.fromisoformat(stamps['first_result']) - datetime.fromisoformat(stamps['started'])).total_seconds())
        batch = c.execute("SELECT MIN(at) FROM mini_search_events WHERE search_id=? AND event='first_batch'", (search_id,)).fetchone()[0]
        from api.search_strategy import Bounds
        return {"rated": rated, "suitable": suitable, "returned": len(json.loads(row['items'])),
                "ttfl_seconds": ttfl, "goal": json.loads(row['filters']).get('goal', ''),
                "first_batch_seconds": max(0, (datetime.fromisoformat(batch)-datetime.fromisoformat(row['created_at'])).total_seconds()) if batch else None,
                "batch_size":Bounds().batch, "status":row['status'],
                "policy":json.loads(row['filters']).get('_policy')}


def search_policy_history(search: dict) -> list[dict]:
    from api.search_strategy import Bounds, VERSION, cohort
    signature = cohort(search)
    history = []
    with _conn() as c:
        rows = c.execute("SELECT id,filters,created_at,status FROM mini_searches WHERE tg_id=? AND project=?"
                         " AND project_kind=? AND kind=? AND status IN ('done','failed','canceled')"
                         " ORDER BY id DESC LIMIT 100", (search['tg_id'], search['project'], search['project_kind'], search['kind'])).fetchall()
        for row in rows:
            filters = json.loads(row['filters'])
            policy = filters.get('_policy', {})
            if policy.get('version') != VERSION or policy.get('cohort') != signature:
                continue
            if not c.execute("SELECT 1 FROM mini_search_events WHERE search_id=? AND event='started' LIMIT 1", (row['id'],)).fetchone():
                continue
            event = c.execute("SELECT at,payload FROM mini_search_events WHERE search_id=? AND event='first_batch' ORDER BY at LIMIT 1", (row['id'],)).fetchone()
            ratings, seconds = [], None
            if event:
                keys = json.loads(event['payload']).get('keys', [])
                votes = dict(c.execute("SELECT result_key,suitable FROM mini_search_feedback WHERE search_id=?", (row['id'],)))
                if len(set(keys)) == Bounds().batch and all(key in votes for key in keys):
                    ratings = [(key, bool(votes[key])) for key in keys]
                seconds = max(0, (datetime.fromisoformat(event['at']) - datetime.fromisoformat(row['created_at'])).total_seconds())
            canceled = c.execute("SELECT MIN(at) FROM mini_search_events WHERE search_id=? AND event='canceled'", (row['id'],)).fetchone()[0]
            observed = max(0, (datetime.fromisoformat(canceled) - datetime.fromisoformat(row['created_at'])).total_seconds()) if canceled else None
            history.append({'strategy':policy['name'], 'attempt':policy.get('attempt', 0), 'batch_seconds':seconds, 'ratings':ratings,
                            'censored':row['status'] == 'canceled' and seconds is None, 'observed_seconds':observed})
    return history


def prepare_search_policy(search: dict) -> dict:
    from api.search_strategy import VERSION, choose, cohort
    # При восстановлении не переименовываем уже начатый эксперимент.
    existing = search['filters'].get('_policy')
    if existing and existing.get('version') == VERSION:
        return existing
    choice = {**choose(search_policy_history(search)), 'cohort':cohort(search)}
    with _conn() as c:
        c.execute("UPDATE mini_searches SET filters=json_set(filters,'$._policy',json(?)) WHERE id=? AND tg_id=? AND status='running'",
                  (json.dumps(choice), search['id'], search['tg_id']))
    search['filters']['_policy'] = choice
    return choice


def claim_search(*, kinds: set[str] | None = None) -> dict | None:
    if kinds is not None and not kinds:
        return None
    condition = f" AND kind IN ({','.join('?' for _ in kinds)})" if kinds is not None else ""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        # FIFO по времени готовности. NULL — старые задачи до миграции.
        now = _search_clock()
        row = c.execute("SELECT * FROM mini_searches WHERE status='queued' AND (ready_at IS NULL OR ready_at<=?)"
                        " AND (remaining_seconds IS NULL OR remaining_seconds>0)"
                        " AND (deadline_at IS NULL OR deadline_at>?)" + condition +
                        " ORDER BY ready_at,id LIMIT 1", (now, now, *tuple(kinds or ()))).fetchone()
        if row is None:
            return None
        c.execute("UPDATE mini_searches SET status='running' WHERE id=?", (row["id"],))
        first = c.execute("INSERT INTO mini_search_events(search_id,event,at) SELECT ?,'started',? WHERE NOT EXISTS"
                          " (SELECT 1 FROM mini_search_events WHERE search_id=? AND event='started')",
                          (row["id"], _now(), row["id"])).rowcount
        search = _search_record(row)
        duration = search['filters'].get('_window_seconds')
        if duration and search['deadline_at'] is None:
            # Один абсолютный дедлайн от первого захвата, даже если аккаунты достанутся в разное время.
            search['deadline_at'] = now + duration
            c.execute("UPDATE mini_searches SET deadline_at=? WHERE tg_id=? AND COALESCE(batch_id,id)=?"
                      " AND status IN ('queued','running') AND deadline_at IS NULL",
                      (search['deadline_at'], row['tg_id'], row['batch_id'] or row['id']))
        if not first and (row["kind"] == "people" or duration):
            c.execute("INSERT INTO mini_search_events(search_id,event,at) VALUES (?,'resumed',?)", (row["id"], _now()))
        if duration:
            search['round_index'] = c.execute("SELECT count(*) FROM mini_search_events WHERE search_id=? AND event='resumed'",
                                               (row['id'],)).fetchone()[0]
        return {**search, "status": "running"}


def search_window_remaining(search: dict) -> float:
    return max(0.0, search['deadline_at'] - _search_clock())


def requeue_window_search(search: dict, *, pause: float, stats: dict | None = None) -> None:
    ready = min(search['deadline_at'], _search_clock() + pause)
    payload = json.dumps(stats) if stats is not None else None
    with _conn() as c:
        changed = c.execute("UPDATE mini_searches SET status='queued',ready_at=?,"
                            " filters=CASE WHEN ? IS NULL THEN filters ELSE json_set(filters,'$._group_stats',json(?)) END"
                            " WHERE id=? AND status='running' AND deadline_at=?",
                            (ready, payload, payload, search['id'], search['deadline_at'])).rowcount
        if changed:
            c.execute("INSERT INTO mini_search_events VALUES (?,'paused',?,?)", (search['id'], _now(),
                      json.dumps({'ready_at': ready, 'deadline_at': search['deadline_at']})))


def requeue_people_search(search_id: int, remaining_seconds: float, *, pause: float) -> None:
    # Паузу списываем один раз; ожидание за другими задачами бюджет не расходует.
    delay = min(pause, remaining_seconds)
    with _conn() as c:
        ready_at = _search_clock() + delay
        updated = c.execute("UPDATE mini_searches SET status='queued',ready_at=?,remaining_seconds=?"
                            " WHERE id=? AND kind='people' AND status='running'",
                            (ready_at, remaining_seconds - delay, search_id)).rowcount
        if updated:
            c.execute("INSERT INTO mini_search_events VALUES (?,'paused',?,?)", (search_id, _now(),
                      json.dumps({"ready_at": ready_at, "remaining_seconds": remaining_seconds - delay})))


def finish_cooled_people_searches() -> None:
    # Для завершения уже отработавшего поиска аккаунт не нужен.
    with _conn() as c:
        now = _search_clock()
        rows = c.execute("UPDATE mini_searches SET status='done' WHERE status='queued'"
                         " AND (deadline_at<=? OR (kind='people' AND remaining_seconds=0 AND ready_at<=?))"
                         " RETURNING id", (now, now)).fetchall()
        if rows:
            at = _now()
            c.executemany("INSERT INTO mini_search_events VALUES (?,'finished',?,'{\"failed\":false}')",
                          [(row['id'], at) for row in rows])


def _record_publication(c, row, items):
    from api.search_strategy import Bounds
    at, sid = _now(), row["id"]
    events = {r[0] for r in c.execute("SELECT event FROM mini_search_events WHERE search_id=?", (sid,))}
    if items and 'first_result' not in events:
        c.execute("INSERT INTO mini_search_events(search_id,event,at) VALUES (?,'first_result',?)", (sid, at))
    if len(items) >= Bounds().batch and 'first_batch' not in events:
        keys = [search_result_key(row['kind'], item) for item in items[:Bounds().batch]]
        c.execute("INSERT INTO mini_search_events VALUES (?,'first_batch',?,?)", (sid, at, json.dumps({'keys':keys})))
    before = len(json.loads(row['items']))
    if len(items) > before:
        categories = {}
        for item in items[before:]:
            category = item.get('evidence', {}).get('kind', row['kind'])
            categories[category] = categories.get(category, 0) + 1
        c.execute("INSERT INTO mini_search_events VALUES (?,'published',?,?)", (sid,at,json.dumps({'count':len(items),'new':len(items)-before,'categories':categories})))


def publish_search_results(search_id: int, items: list[dict], *, kind: str | None = None) -> None:
    # Транзакция не позволяет запоздалой публикации воскресить отменённый поиск.
    with _conn() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute("SELECT id,kind,items FROM mini_searches WHERE id=? AND status='running'", (search_id,)).fetchone()
        if row is None or (kind is not None and row['kind'] != kind):
            return
        _record_publication(c, row, items)
        c.execute("UPDATE mini_searches SET items=? WHERE id=? AND status='running'", (json.dumps(items, ensure_ascii=False), search_id))


def publish_search_people(search_id: int, items: list[dict]) -> None:
    publish_search_results(search_id, items, kind='people')


def finish_search(search_id: int, items: list[dict] | None, *, stats: dict | None = None) -> None:
    with _conn() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute("SELECT id,kind,items FROM mini_searches WHERE id=? AND status='running'", (search_id,)).fetchone()
        if row is None:
            return
        if items is not None:
            _record_publication(c, row, items)
        c.execute("INSERT INTO mini_search_events VALUES (?,'finished',?,?)", (search_id,_now(),json.dumps({'failed':items is None})))
        if items is None:
            c.execute("UPDATE mini_searches SET status='failed' WHERE id=? AND status='running'", (search_id,))
        elif stats is not None:
            c.execute("UPDATE mini_searches SET status='done',items=?,filters=json_set(filters,'$._group_stats',json(?))"
                      " WHERE id=? AND status='running'",
                      (json.dumps(items, ensure_ascii=False), json.dumps(stats), search_id))
        else:
            c.execute("UPDATE mini_searches SET status='done',items=? WHERE id=? AND status='running'",
                      (json.dumps(items, ensure_ascii=False), search_id))


def cancel_search(tg_id: int, search_id: int) -> str | None:
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        changed = c.execute("UPDATE mini_searches SET status='canceled' WHERE id=? AND tg_id=?"
                            " AND status IN ('queued','running')", (search_id, tg_id)).rowcount
        if changed:
            c.execute("INSERT INTO mini_search_events(search_id,event,at) VALUES (?,'canceled',?)", (search_id, _now()))
        row = c.execute("SELECT status FROM mini_searches WHERE id=? AND tg_id=?",
                        (search_id, tg_id)).fetchone()
        return row["status"] if row else None


def search_canceled(search_id: int) -> bool:
    with _conn() as c:
        return c.execute("SELECT 1 FROM mini_searches WHERE id=? AND status='canceled'",
                         (search_id,)).fetchone() is not None


def recover_searches() -> None:
    with _conn() as c:
        c.execute("UPDATE mini_searches SET status='queued' WHERE status='running'")


def _paid_messages(c: sqlite3.Connection, tg_id: int) -> int:
    # У старых аккаунтов общий баланс смешивал подарки и покупки. После первой
    # покупки считаем старые отправки платными, чтобы не выдать подарок за оплату.
    paid, first = c.execute(
        "SELECT COALESCE(SUM(messages),0),MIN(paid_at) FROM mini_payments WHERE tg_id=? AND status='paid'",
        (tg_id,),
    ).fetchone()
    if not first:
        return 0
    spent = c.execute(
        "SELECT COUNT(*) FROM mini_taps WHERE tg_id=? AND created_at>=? AND balance_debit=1"
        " AND status IN ('queued','sending','sent')",
        (tg_id, first),
    ).fetchone()[0]
    balance = c.execute("SELECT balance FROM mini_users WHERE tg_id=?", (tg_id,)).fetchone()[0]
    return max(0, min(balance, paid - spent))


def paid_messages(tg_id: int) -> int:
    with _conn() as c:
        return _paid_messages(c, tg_id)


def enqueue_selected(tg_id: int, search_id: int, username: str, text: str, max_pending: int,
                     *, free: bool = False) -> str:
    """Проверяет владельца результата и ставит сообщение в очередь в одной транзакции."""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        search = c.execute(
            "SELECT items FROM mini_searches WHERE id=? AND tg_id=? AND kind='people' AND items!='[]'",
            (search_id, tg_id),
        ).fetchone()
        item = next((item for item in json.loads(search["items"]) if item["username"] == username), None) if search else None
        if item is None:
            return "missing"
        lead = c.execute("SELECT id,status FROM mini_leads WHERE tg_id=? AND username=? COLLATE NOCASE"
                         " ORDER BY status='new', id LIMIT 1", (tg_id, username)).fetchone()
        if lead and lead["status"] != "new":
            return "duplicate"
        pending = c.execute("SELECT COUNT(*) FROM mini_taps WHERE tg_id=? AND status IN ('queued','sending')",
                            (tg_id,)).fetchone()[0]
        if pending >= max_pending:
            return "busy"
        if not free and _paid_messages(c, tg_id) < 1:
            return "payment"
        _queue_outreach_item(c, tg_id, username, item, lead, text, free)
        return "queued"


def _queue_outreach_item(c, tg_id, username, item, lead, text, free):
    if lead:
        lead_id = lead["id"]
        c.execute("UPDATE mini_leads SET status='reserved' WHERE id=?", (lead_id,))
    else:
        lead_id = c.execute(
            "INSERT INTO mini_leads (tg_id,username,user_id,name,why,status,created_at)"
            " VALUES (?,?,?,?,?,'reserved',?)",
            (tg_id, username, item.get("user_id"), item.get("name"), item.get("why"), _now()),
        ).lastrowid
    if not free:
        c.execute("UPDATE mini_users SET balance=balance-1 WHERE tg_id=?", (tg_id,))
    c.execute("INSERT INTO mini_taps (tg_id,selected_lead_id,message_text,created_at,balance_debit)"
              " VALUES (?,?,?,?,?)", (tg_id, lead_id, text, _now(), int(not free)))
    _bump_tap_counters(c, tg_id)


def enqueue_outreach(tg_id: int, recipients: list[tuple[int, int]], text: str, max_pending: int | None = None,
                     *, free: bool = False) -> tuple[str, int]:
    """Пачка либо полностью попадает в обычную очередь, либо не меняет её."""
    if not recipients:
        return "missing", 0
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        seen, cached, plan = set(), {}, []
        for search_id, idx in recipients:
            if search_id not in cached:
                row = c.execute("SELECT items FROM mini_searches WHERE id=? AND tg_id=? AND kind='people' AND items!='[]'",
                                (search_id, tg_id)).fetchone()
                cached[search_id] = json.loads(row["items"]) if row else []
            items = cached[search_id]
            if not 0 <= idx < len(items) or not items[idx].get("username"):
                return "missing", 0
            item = items[idx]
            username = item["username"].lower()
            lead = c.execute("SELECT id,status FROM mini_leads WHERE tg_id=? AND username=? COLLATE NOCASE"
                             " ORDER BY status='new', id LIMIT 1", (tg_id, username)).fetchone()
            if username in seen or (lead and lead["status"] != "new"):
                return "duplicate", 0
            seen.add(username)
            plan.append((username, item, lead))
        count = len(plan)
        if max_pending is not None:
            pending = c.execute("SELECT COUNT(*) FROM mini_taps WHERE tg_id=? AND status IN ('queued','sending')",
                                (tg_id,)).fetchone()[0]
            if pending + count > max_pending:
                return "busy", 0
        if not free and _paid_messages(c, tg_id) < count:
            return "payment", 0
        for username, item, lead in plan:
            _queue_outreach_item(c, tg_id, username, item, lead, text, free)
        return "queued", count

def selected_lead(tg_id: int, lead_id: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM mini_leads WHERE id=? AND tg_id=? AND status='reserved'",
                        (lead_id, tg_id)).fetchone()
        return dict(row) if row else None


# ──────────────────────────────────────────────────────────────────────────
#  Нажатия: одно нажатие — одно сообщение
# ──────────────────────────────────────────────────────────────────────────

def stream_job_id(tg_id: int) -> str:
    return f"tap-{tg_id}"


def ensure_stream(tg_id: int) -> str:
    """Метка, по которой диалоги принадлежат покупателю: sends.job_id всех его нажатий."""
    job = stream_job_id(tg_id)
    with _conn() as c:
        if not c.execute("SELECT 1 FROM mini_campaigns WHERE job_id=?", (job,)).fetchone():
            c.execute("INSERT INTO mini_campaigns (tg_id, job_id, text, total, reserved, status, created_at)"
                      " VALUES (?,?,?,?,?,?,?)", (tg_id, job, "", 0, 0, "stream", _now()))
    return job


def enqueue_tap(tg_id: int) -> int:
    with _conn() as c:
        cur = c.execute("INSERT INTO mini_taps (tg_id, created_at) VALUES (?,?)", (tg_id, _now()))
        _bump_tap_counters(c, tg_id)
        return int(cur.lastrowid)


def pending_taps(tg_id: int) -> int:
    with _conn() as c:
        row = c.execute("SELECT COUNT(*) n FROM mini_taps WHERE tg_id=? AND status IN ('queued','sending')",
                        (tg_id,)).fetchone()
        return int(row["n"])


def transit(tg_id: int) -> list[dict]:
    """Сообщения «в пути»: нажатия, которые ещё не ушли. stage: search — ищем человека, send — человек найден,
    сообщение отправляется. Людей находят в порядке нажатий, поэтому «отправляются» самые старые.

    waiting_s — сколько нажатие уже ждёт.

    can_cancel — предлагать ли забрать попытку назад. Только когда человек найден, а
    отправить им некем (пул пуст): ждать нечего, и решать должен покупатель. Пока идёт
    обычный поиск, кнопки нет — это штатная работа, и дёргать человека незачем.
    """
    now = datetime.now(timezone.utc)
    with _conn() as c:
        taps = c.execute("SELECT id, created_at, status, stalled_at, selected_lead_id, message_text FROM mini_taps"
                         " WHERE tg_id=? AND status IN ('queued','sending') ORDER BY id", (tg_id,)).fetchall()
        ready = c.execute("SELECT COUNT(*) n FROM mini_leads WHERE tg_id=? AND status='new'", (tg_id,)).fetchone()["n"]
    out = []
    for i, t in enumerate(taps):
        try:
            waited = (now - datetime.fromisoformat(t["created_at"])).total_seconds()
        except Exception:  # noqa: BLE001 — кривая дата не должна прятать карточку
            waited = 0.0
        out.append({"id": t["id"], "at": t["created_at"],
                    "stage": "send" if t["selected_lead_id"] or i < ready else "search",
                    **({"text": t["message_text"]} if t["message_text"] else {}),
                    "waiting_s": int(waited),
                    # отменять можно только застрявшее и только пока оно не пошло в Telegram
                    "can_cancel": t["status"] == "queued" and bool(t["stalled_at"])})
    return out


def cancel_tap(tap_id: int, tg_id: int) -> bool:
    """Покупатель сам отменил застрявшее сообщение: возвращаем попытку на баланс.

    Отменить можно только своё, только пока отправка не началась и только если воркер
    уже уткнулся в пустой пул (stalled_at). Правило держится здесь, а не на фронте:
    иначе любой запрос к API забирал бы попытку у нажатия, которое спокойно ищет человека.
    Идемпотентно — повторный вызов ничего не начислит.
    """
    with _conn() as c:
        cur = c.execute("UPDATE mini_taps SET status='canceled', error=?, done_at=?"
                        " WHERE id=? AND tg_id=? AND status='queued' AND stalled_at IS NOT NULL",
                        ("отменено покупателем", _now(), tap_id, tg_id))
        if not cur.rowcount:
            return False
        c.execute("UPDATE mini_leads SET status='new' WHERE status='reserved' AND id="
                  "(SELECT selected_lead_id FROM mini_taps WHERE id=?)", (tap_id,))
        c.execute("UPDATE mini_users SET balance=balance+(SELECT balance_debit FROM mini_taps WHERE id=?)"
                  " WHERE tg_id=?", (tap_id, tg_id))
        return True


def sent_total(tg_id: int) -> int:
    with _conn() as c:
        row = c.execute("SELECT COUNT(*) n FROM mini_taps WHERE tg_id=? AND status='sent'", (tg_id,)).fetchone()
        return int(row["n"])


# ──────────────────────────────────────────────────────────────────────────
#  Воронка покупателя: нажатия, покупки, время до отправки, сессии
# ──────────────────────────────────────────────────────────────────────────

SESSION_IDLE_S = 90.0          # столько тишины — и считаем, что мини-апп закрыли


def _bump_tap_counters(c, tg_id: int) -> None:
    """Нажатие: +1 к общему счётчику и, пока покупок не было, к бесплатным.

    Бесплатным считаем всё, что потрачено до первой оплаты: подарочные сообщения и есть
    та проба, по которой человек решает, покупать ли. После оплаты счётчик замирает.
    """
    c.execute("UPDATE mini_users SET taps_total=taps_total+1,"
              " free_spent=free_spent+(CASE WHEN first_purchase=0 THEN 1 ELSE 0 END)"
              " WHERE tg_id=?", (tg_id,))


def note_sent(tg_id: int, tap_created_at: str | None) -> None:
    """Сообщение дошло: запоминаем первое и копим время от нажатия до отправки.

    Меряем именно весь путь, вместе с поиском человека и ожиданием аккаунта: покупателя
    интересует, когда его сообщение уйдёт, а не сколько заняла наша последняя операция.
    """
    secs = None
    if tap_created_at:
        try:
            secs = (datetime.now(timezone.utc) - datetime.fromisoformat(tap_created_at)).total_seconds()
        except Exception:  # noqa: BLE001 — кривая дата не повод терять сам факт отправки
            secs = None
    with _conn() as c:
        if secs is not None and secs >= 0:
            c.execute("UPDATE mini_users SET send_time_total_s=send_time_total_s+?, send_time_n=send_time_n+1"
                      " WHERE tg_id=?", (secs, tg_id))
        c.execute("UPDATE mini_users SET first_sent_at=? WHERE tg_id=? AND first_sent_at IS NULL",
                  (_now(), tg_id))


def note_purchase(tg_id: int, pack_id: str) -> None:
    """Оплата прошла: +1 к покупкам, отметка первой и счётчик по конкретному пакету."""
    with _conn() as c:
        row = c.execute("SELECT packs_bought FROM mini_users WHERE tg_id=?", (tg_id,)).fetchone()
        try:
            packs = json.loads((row["packs_bought"] if row else None) or "{}")
            if not isinstance(packs, dict):
                packs = {}
        except (json.JSONDecodeError, TypeError):
            packs = {}
        packs[pack_id] = int(packs.get(pack_id, 0)) + 1
        c.execute("UPDATE mini_users SET purchases_count=purchases_count+1, packs_bought=?,"
                  " first_purchase=1,"
                  " first_purchase_at=COALESCE(first_purchase_at, ?)"
                  " WHERE tg_id=?", (json.dumps(packs, ensure_ascii=False), _now(), tg_id))


def session_open(tg_id: int) -> None:
    """Мини-апп открыли. Незакрытую прошлую сессию сперва закрываем по последнему пингу."""
    with _conn() as c:
        row = c.execute("SELECT session_open_at, session_ping_at FROM mini_users WHERE tg_id=?",
                        (tg_id,)).fetchone()
        if row and row["session_open_at"]:
            _close_session(c, tg_id, row["session_open_at"], row["session_ping_at"])
        c.execute("UPDATE mini_users SET session_open_at=?, session_ping_at=? WHERE tg_id=?",
                  (_now(), _now(), tg_id))


def session_ping(tg_id: int) -> None:
    """Признак жизни. Если открытой сессии нет — начинаем новую.

    Пинг означает «человек здесь», и сервер сам решает, продолжение это или новое
    посещение: сессию мог закрыть уборщик, пока приложение было свёрнуто. Так фронту
    не нужно угадывать, и свёрнутое на минуту окно не превращается в две сессии.
    """
    with _conn() as c:
        cur = c.execute("UPDATE mini_users SET session_ping_at=? WHERE tg_id=? AND session_open_at IS NOT NULL",
                        (_now(), tg_id))
        if not cur.rowcount:
            c.execute("UPDATE mini_users SET session_open_at=?, session_ping_at=? WHERE tg_id=?",
                      (_now(), _now(), tg_id))


def session_close(tg_id: int) -> None:
    with _conn() as c:
        row = c.execute("SELECT session_open_at, session_ping_at FROM mini_users WHERE tg_id=?",
                        (tg_id,)).fetchone()
        if row and row["session_open_at"]:
            _close_session(c, tg_id, row["session_open_at"], row["session_ping_at"])


def _close_session(c, tg_id: int, opened: str, last_ping: str | None) -> None:
    """Длительность считаем до последнего пинга, а не до «сейчас».

    Мобильный вебвью часто уходит молча: событие закрытия не доходит. Если брать текущее
    время, в среднее попадут часы висящей вкладки — поэтому верим последнему признаку жизни.
    """
    try:
        start = datetime.fromisoformat(opened)
        end = datetime.fromisoformat(last_ping) if last_ping else start
        secs = max((end - start).total_seconds(), 0.0)
    except Exception:  # noqa: BLE001 — битые даты не должны ронять закрытие сессии
        secs = 0.0
    c.execute("UPDATE mini_users SET sessions_count=sessions_count+1, session_total_s=session_total_s+?,"
              " session_open_at=NULL, session_ping_at=NULL WHERE tg_id=?", (secs, tg_id))


def close_stale_sessions() -> int:
    """Сессии, от которых давно нет признаков жизни: приложение закрыли, не сказав нам."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=SESSION_IDLE_S)).isoformat()
    with _conn() as c:
        rows = c.execute("SELECT tg_id, session_open_at, session_ping_at FROM mini_users"
                         " WHERE session_open_at IS NOT NULL"
                         "   AND COALESCE(session_ping_at, session_open_at) < ?", (cutoff,)).fetchall()
        for r in rows:
            _close_session(c, r["tg_id"], r["session_open_at"], r["session_ping_at"])
        return len(rows)


def note_reply(*, username: str | None, peer_id: int | str | None) -> None:
    """Лид ответил: +1 к входящим его покупателю, и если это первый ответ от него — +1 к ответившим.

    Ищем владельца по имени лида: именно по нему мы и писали. Второй счётчик важнее
    первого — он показывает, сколько людей вообще откликнулось, а не сколько реплик
    написал один разговорчивый.
    """
    uname = (username or "").lstrip("@").lower()
    if not uname:
        return
    with _conn() as c:
        rows = c.execute("SELECT tg_id, id, replied FROM mini_leads WHERE lower(username)=?",
                         (uname,)).fetchall()
        for r in rows:
            c.execute("UPDATE mini_users SET replies_total=replies_total+1 WHERE tg_id=?", (r["tg_id"],))
            if not r["replied"]:
                c.execute("UPDATE mini_leads SET replied=1, replied_at=? WHERE id=?", (_now(), r["id"]))
                c.execute("UPDATE mini_users SET replied_leads=replied_leads+1 WHERE tg_id=?", (r["tg_id"],))


def all_users() -> list[dict]:
    """Все покупатели — для сводной аналитики оператора."""
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT tg_id, username, first_name FROM mini_users"
                                           " ORDER BY tg_id")]


def funnel(tg_id: int, pack_ids: list[str] | None = None) -> dict:
    """Воронка одного покупателя. packs — счётчики в порядке pack_ids, как просили: [1, 4, 2]."""
    with _conn() as c:
        row = c.execute("SELECT * FROM mini_users WHERE tg_id=?", (tg_id,)).fetchone()
    if row is None:
        return {}
    d = dict(row)
    try:
        bought = json.loads(d.get("packs_bought") or "{}")
    except (json.JSONDecodeError, TypeError):
        bought = {}
    ids = pack_ids or sorted(bought)
    return {
        "tg_id": tg_id,
        "taps_total": d.get("taps_total") or 0,
        "free_spent": d.get("free_spent") or 0,
        "first_purchase": int(d.get("first_purchase") or 0),
        "first_purchase_at": d.get("first_purchase_at"),
        "purchases_count": d.get("purchases_count") or 0,
        "packs": [int(bought.get(p, 0)) for p in ids],
        "packs_by_id": {p: int(bought.get(p, 0)) for p in ids},
        "first_sent_at": d.get("first_sent_at"),
        "replied_leads": d.get("replied_leads") or 0,
        "replies_total": d.get("replies_total") or 0,
        "avg_send_s": round((d["send_time_total_s"] / d["send_time_n"]), 1) if d.get("send_time_n") else None,
        "sessions_count": d.get("sessions_count") or 0,
        "avg_session_s": round((d["session_total_s"] / d["sessions_count"]), 1) if d.get("sessions_count") else None,
        "reply_rate": _reply_rate(tg_id, d.get("replied_leads") or 0),
    }


def _reply_rate(tg_id: int, replied: int) -> float | None:
    """Доля ответивших считается от ДОСТАВЛЕННЫХ сообщений, а не от нажатий.

    Нажатие могло вообще не дойти до человека — сгореть на ослепшем аккаунте или
    висеть в очереди. Делить на нажатия значило бы занижать качество лидов нашими
    собственными сбоями.
    """
    with _conn() as c:
        sent = c.execute("SELECT COUNT(*) n FROM mini_leads WHERE tg_id=? AND status='sent'",
                         (tg_id,)).fetchone()["n"]
    return round(replied / sent, 3) if sent else None


def recompute_funnel(tg_id: int | None = None) -> int:
    """Пересчёт счётчиков из первоисточников: нажатий и платежей.

    Нужен для тех, кто пользовался сервисом до появления этих полей, и как страховка от
    рассинхрона: событийные счётчики быстры, но историей правды остаются сами таблицы.
    Сессии не трогаем — их до сих пор никто не записывал, восстановить неоткуда.
    """
    with _conn() as c:
        ids = [tg_id] if tg_id else [r["tg_id"] for r in c.execute("SELECT tg_id FROM mini_users")]
        for uid in ids:
            taps = c.execute("SELECT COUNT(*) n FROM mini_taps WHERE tg_id=?", (uid,)).fetchone()["n"]
            pays = c.execute("SELECT pack_id, paid_at FROM mini_payments WHERE tg_id=? AND status='paid'"
                             " ORDER BY paid_at", (uid,)).fetchall()
            packs: dict[str, int] = {}
            for p in pays:
                packs[p["pack_id"]] = packs.get(p["pack_id"], 0) + 1
            first_pay = pays[0]["paid_at"] if pays else None
            # до первой оплаты человек тратил подарочные — именно это и есть бесплатная проба
            free = c.execute("SELECT COUNT(*) n FROM mini_taps WHERE tg_id=?"
                             " AND (? IS NULL OR created_at < ?)", (uid, first_pay, first_pay)).fetchone()["n"]
            sent = c.execute("SELECT created_at, done_at FROM mini_taps WHERE tg_id=? AND status='sent'"
                             " AND done_at IS NOT NULL ORDER BY done_at", (uid,)).fetchall()
            total_s, n = 0.0, 0
            for s in sent:
                try:
                    dt = (datetime.fromisoformat(s["done_at"]) - datetime.fromisoformat(s["created_at"])).total_seconds()
                except Exception:  # noqa: BLE001
                    continue
                if dt >= 0:
                    total_s += dt
                    n += 1
            # ответы восстанавливаем из переписки: входящие в диалогах с его лидами
            rep = c.execute(
                "SELECT COUNT(*) people, COALESCE(SUM(nin),0) msgs FROM ("
                "  SELECT (SELECT COUNT(*) FROM inbox_messages im"
                "          WHERE im.conversation_id=ic.id AND im.direction='in'"
                "            AND im.status!='deleted') nin"
                "  FROM inbox_conversations ic"
                "  JOIN mini_leads ml ON lower(ltrim(ic.username,'@'))=lower(ml.username)"
                "  WHERE ml.tg_id=?) WHERE nin > 0", (uid,)).fetchone()
            c.execute("UPDATE mini_users SET taps_total=?, free_spent=?, purchases_count=?, packs_bought=?,"
                      " first_purchase=?, first_purchase_at=?, first_sent_at=?,"
                      " send_time_total_s=?, send_time_n=?, replied_leads=?, replies_total=? WHERE tg_id=?",
                      (taps, free, len(pays), json.dumps(packs, ensure_ascii=False),
                       1 if pays else 0, first_pay,
                       sent[0]["done_at"] if sent else None, total_s, n,
                       rep["people"] or 0, rep["msgs"] or 0, uid))
            # и отмечаем сами лиды, чтобы повторная реплика не считалась новым откликом
            c.execute("UPDATE mini_leads SET replied=1 WHERE tg_id=? AND lower(username) IN ("
                      "  SELECT lower(ltrim(ic.username,'@')) FROM inbox_conversations ic"
                      "  WHERE EXISTS (SELECT 1 FROM inbox_messages im WHERE im.conversation_id=ic.id"
                      "                AND im.direction='in' AND im.status!='deleted'))", (uid,))
        return len(ids)


def claim_next_tap() -> dict | None:
    """Берёт самое старое нажатие, для которого человек уже найден, и помечает его «отправляется»."""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT * FROM mini_taps t WHERE t.status='queued'"
            " AND (t.selected_lead_id IS NOT NULL OR"
            " EXISTS (SELECT 1 FROM mini_leads l WHERE l.tg_id=t.tg_id AND l.status='new'))"
            " ORDER BY t.id LIMIT 1").fetchone()
        if row is None:
            return None
        cur = c.execute("UPDATE mini_taps SET status='sending' WHERE id=? AND status='queued'", (row["id"],))
        return dict(row) if cur.rowcount else None


def release_tap(tap_id: int, *, stalled: bool = False) -> None:
    """Вернуть нажатие в очередь (нет свободного аккаунта, сбой аккаунта).

    stalled — человек уже найден, но отправить им некем. Это единственный случай, когда
    покупателю показывают «Отменить»: ждать тут нечего, пул пуст, и решать должен он.
    Обычный поиск человека такой отметки не получает — он идёт своим чередом.
    """
    with _conn() as c:
        c.execute("UPDATE mini_taps SET status='queued', stalled_at=? WHERE id=? AND status='sending'",
                  (_now() if stalled else None, tap_id))


def recover_taps() -> int:
    """После перезапуска сервиса «отправляющиеся» нажатия снова в очередь."""
    with _conn() as c:
        return c.execute("UPDATE mini_taps SET status='queued' WHERE status='sending'").rowcount


def finish_tap(tap_id: int, *, status: str, target: str | None = None,
               account: str | None = None, error: str | None = None) -> dict | None:
    """Закрывает нажатие. При ошибке сообщение возвращается на баланс. Идемпотентно."""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM mini_taps WHERE id=?", (tap_id,)).fetchone()
        if row is None or row["status"] in ("sent", "failed", "canceled"):
            return None
        c.execute("UPDATE mini_taps SET status=?, target=?, account=?, error=?, done_at=? WHERE id=?",
                  (status, target, account, (error or "")[:300] or None, _now(), tap_id))
        if status == "failed" and row["balance_debit"]:
            c.execute("UPDATE mini_users SET balance=balance+1 WHERE tg_id=?", (row["tg_id"],))
        if row["selected_lead_id"] is not None:
            c.execute("UPDATE mini_leads SET status=? WHERE id=? AND status='reserved'",
                      ("sent" if status == "sent" else "failed", row["selected_lead_id"]))
        out = dict(row)
    if status == "sent":
        note_sent(out["tg_id"], out.get("created_at"))
    return out


def expired_taps(max_age_s: float) -> list[dict]:
    """Нажатия, которые слишком долго ждут (свободного аккаунта или поиска человека)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max_age_s)).isoformat()
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM mini_taps WHERE status='queued' AND created_at < ?", (cutoff,))]


def oldest_waiting_tap(tg_id: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM mini_taps WHERE tg_id=? AND status='queued' ORDER BY id LIMIT 1",
                        (tg_id,)).fetchone()
        return dict(row) if row else None


def fail_waiting(tg_id: int, count: int, why: str) -> int:
    """Нужных людей не нашли: столько же ждущих нажатий не уйдёт, сообщения возвращаются на баланс.
    Закрываем самые новые: старые дождутся людей, которых уже нашли."""
    with _conn() as c:
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM mini_taps WHERE tg_id=? AND status='queued' ORDER BY id DESC LIMIT ?", (tg_id, count))]
    return sum(1 for i in ids if finish_tap(i, status="failed", error=why))


def newest_queued_tap(tg_id: int) -> int:
    """Номер самого нового ждущего нажатия (0 — таких нет): граница того, под что идёт текущий поиск."""
    with _conn() as c:
        row = c.execute("SELECT COALESCE(MAX(id), 0) n FROM mini_taps WHERE tg_id=? AND status='queued' AND selected_lead_id IS NULL",
                        (tg_id,)).fetchone()
        return int(row["n"])


def fail_waiting(tg_id: int, count: int, why: str, upto_id: int | None = None) -> int:
    """Нужных людей не нашли: столько же ждущих нажатий не уйдёт, сообщения возвращаются на баланс.
    Закрываем самые новые из тех, под которые шёл поиск (upto_id): старые дождутся найденных людей."""
    with _conn() as c:
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM mini_taps WHERE tg_id=? AND status='queued' AND selected_lead_id IS NULL AND id<=? ORDER BY id DESC LIMIT ?",
            (tg_id, upto_id if upto_id is not None else 1 << 62, count))]
    return sum(1 for i in ids if finish_tap(i, status="failed", error=why))


def last_failed_tap(tg_id: int) -> dict | None:
    """Последнее нажатие, которое не ушло (сообщение вернулось на баланс): экран говорит почему."""
    with _conn() as c:
        row = c.execute("SELECT id, error, done_at, balance_debit FROM mini_taps WHERE tg_id=? AND status='failed'"
                        " ORDER BY id DESC LIMIT 1", (tg_id,)).fetchone()
        return dict(row) if row else None


# ──────────────────────────────────────────────────────────────────────────
#  Диалоги покупателя
# ──────────────────────────────────────────────────────────────────────────

_OWNED = (" FROM inbox_conversations ic"
          " JOIN sends s ON s.id = ic.first_send_id"
          " JOIN mini_campaigns m ON m.job_id = s.job_id")


def user_conversations(tg_id: int) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT ic.id, ic.username, ic.display_name, ic.last_message_at,"
            "       ic.last_message_text, ic.last_message_from_me, ic.unread,"
            "       EXISTS(SELECT 1 FROM inbox_messages im WHERE im.conversation_id = ic.id"
            "              AND im.direction='in' AND im.status != 'deleted') AS replied"
            + _OWNED + " WHERE m.tg_id=? ORDER BY ic.last_message_at DESC LIMIT 300",
            (tg_id,)).fetchall()
        return [dict(r) for r in rows]


def conversation_owner(conv_id: int) -> int | None:
    with _conn() as c:
        row = c.execute("SELECT m.tg_id" + _OWNED + " WHERE ic.id=?", (conv_id,)).fetchone()
        return int(row["tg_id"]) if row else None


def mark_edited(conv_id: int, tg_id: int) -> None:
    with _conn() as c:
        c.execute("INSERT INTO mini_msg_edits (conversation_id, tg_id, edited_at) VALUES (?,?,?)"
                  " ON CONFLICT(conversation_id, tg_id) DO UPDATE SET edited_at=excluded.edited_at",
                  (conv_id, tg_id, _now()))


def edited_ids(conv_id: int) -> set[int]:
    with _conn() as c:
        rows = c.execute("SELECT tg_id FROM mini_msg_edits WHERE conversation_id=?", (conv_id,)).fetchall()
        return {int(r["tg_id"]) for r in rows}


def refresh_last_message(conv_id: int) -> None:
    """После правки или удаления пересчитывает «последнее сообщение» диалога для списка чатов."""
    with _conn() as c:
        row = c.execute(
            "SELECT text, sent_at, direction FROM inbox_messages"
            " WHERE conversation_id=? AND status NOT IN ('deleted','failed')"
            " ORDER BY sent_at DESC, id DESC LIMIT 1", (conv_id,)).fetchone()
        if row:
            c.execute("UPDATE inbox_conversations SET last_message_text=?, last_message_at=?,"
                      " last_message_from_me=? WHERE id=?",
                      ((row["text"] or "")[:400], row["sent_at"], 1 if row["direction"] == "out" else 0, conv_id))


def unread_total(tg_id: int) -> int:
    with _conn() as c:
        row = c.execute("SELECT COALESCE(SUM(ic.unread),0) n" + _OWNED + " WHERE m.tg_id=?",
                        (tg_id,)).fetchone()
        return int(row["n"] or 0)


def inbound_since(last_id: int, limit: int = 200) -> list[dict]:
    """Новые входящие в диалогах покупателей — для уведомлений от бота."""
    with _conn() as c:
        rows = c.execute(
            "SELECT im.id msg_id, im.text, ic.id conv_id, ic.display_name, ic.username, m.tg_id, u.lang"
            " FROM inbox_messages im"
            " JOIN inbox_conversations ic ON ic.id = im.conversation_id"
            " JOIN sends s ON s.id = ic.first_send_id"
            " JOIN mini_campaigns m ON m.job_id = s.job_id"
            " LEFT JOIN mini_users u ON u.tg_id = m.tg_id"
            " WHERE im.direction='in' AND im.id > ? ORDER BY im.id LIMIT ?",
            (last_id, limit)).fetchall()
        return [dict(r) for r in rows]


def max_inbound_id() -> int:
    with _conn() as c:
        row = c.execute("SELECT COALESCE(MAX(id),0) n FROM inbox_messages").fetchone()
        return int(row["n"] or 0)


# ──────────────────────────────────────────────────────────────────────────
#  Поддержка: покупатель видит просто «Поддержку», оператор отвечает из Telegram через бота
# ──────────────────────────────────────────────────────────────────────────

def support_add(tg_id: int, direction: str, text: str) -> int:
    with _conn() as c:
        cur = c.execute("INSERT INTO mini_support (tg_id, direction, text, created_at) VALUES (?,?,?,?)",
                        (tg_id, direction, text, _now()))
        return int(cur.lastrowid)


def support_messages(tg_id: int, limit: int = 300) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT id, direction, text, created_at FROM mini_support WHERE tg_id=?"
            " ORDER BY id DESC LIMIT ?", (tg_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]


def support_unread(tg_id: int) -> int:
    with _conn() as c:
        row = c.execute("SELECT COUNT(*) n FROM mini_support WHERE tg_id=? AND direction='out' AND read=0",
                        (tg_id,)).fetchone()
        return int(row["n"])


def support_mark_read(tg_id: int) -> None:
    with _conn() as c:
        c.execute("UPDATE mini_support SET read=1 WHERE tg_id=? AND direction='out' AND read=0", (tg_id,))


def support_undelivered(limit: int = 50) -> list[dict]:
    """Сообщения покупателей, которые ещё не дошли до оператора."""
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT s.id, s.tg_id, s.text, u.first_name, u.last_name, u.username"
            " FROM mini_support s LEFT JOIN mini_users u ON u.tg_id = s.tg_id"
            " WHERE s.direction='in' AND s.delivered=0 ORDER BY s.id LIMIT ?", (limit,))]


def support_mark_delivered(msg_id: int, copies: list[tuple[int, int]]) -> None:
    """copies — (чат оператора, номер сообщения у него) для каждого оператора, кому ушла копия."""
    with _conn() as c:
        c.execute("UPDATE mini_support SET delivered=1 WHERE id=?", (msg_id,))
        c.executemany("INSERT OR REPLACE INTO mini_support_ops (op_chat_id, op_msg_id, support_id) VALUES (?,?,?)",
                      [(chat, mid, msg_id) for chat, mid in copies])


def support_find_by_operator_msg(op_chat_id: int, op_msg_id: int) -> dict | None:
    """Сообщение покупателя, копия которого пришла оператору под этим номером."""
    with _conn() as c:
        row = c.execute(
            "SELECT s.* FROM mini_support_ops o JOIN mini_support s ON s.id = o.support_id"
            " WHERE o.op_chat_id=? AND o.op_msg_id=?", (op_chat_id, op_msg_id)).fetchone()
        return dict(row) if row else None


def operator_registry() -> list[tuple[str, int]]:
    """(имя без @ в нижнем регистре, id) операторов, которые уже открывали бота или приложение."""
    with _conn() as c:
        return [(str(r["key"]).split(":", 1)[1], int(r["value"])) for r in c.execute(
            "SELECT key, value FROM mini_state WHERE key LIKE 'operator:%'") if str(r["value"]).isdigit()]


def ops_threads(order: str = "new", only_waiting: bool = False, q: str = "", limit: int = 300) -> dict:
    """Обращения в поддержку по людям: у каждого последнее сообщение и сколько у него непрочитанного.

    order: new — сначала те, кто писал позже всех; old — сначала те, кто писал раньше всех.
    only_waiting — только те, кому ещё не ответили (последним писал сам человек)."""
    with _conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT g.tg_id, u.first_name, u.last_name, u.username, m.id last_id, m.direction last_dir,"
            "  m.text last_text, m.created_at last_at,"
            "  (SELECT COUNT(*) FROM mini_support x WHERE x.tg_id=g.tg_id AND x.direction='in' AND x.op_read=0) unread,"
            "  (SELECT COUNT(*) FROM mini_support x WHERE x.tg_id=g.tg_id) total"
            " FROM (SELECT tg_id, MAX(id) mid FROM mini_support GROUP BY tg_id) g"
            " JOIN mini_support m ON m.id = g.mid LEFT JOIN mini_users u ON u.tg_id = g.tg_id")]
    counts = {"all": len(rows), "waiting": sum(1 for r in rows if r["last_dir"] == "in"),
              "unread": sum(1 for r in rows if r["unread"])}
    if only_waiting:
        rows = [r for r in rows if r["last_dir"] == "in"]
    needle = (q or "").strip().lower().lstrip("@")
    if needle:
        rows = [r for r in rows if needle in " ".join(str(r[k] or "") for k in
                                                       ("first_name", "last_name", "username", "last_text")).lower()]
    rows.sort(key=lambda r: r["last_id"], reverse=(order != "old"))
    return {"threads": rows[:limit], "counts": counts}


def ops_unread_threads() -> int:
    """Сколько людей написали в поддержку, а оператор ещё не открывал их обращение."""
    with _conn() as c:
        row = c.execute("SELECT COUNT(DISTINCT tg_id) n FROM mini_support WHERE direction='in' AND op_read=0").fetchone()
        return int(row["n"])


def ops_mark_read(tg_id: int) -> None:
    with _conn() as c:
        c.execute("UPDATE mini_support SET op_read=1 WHERE tg_id=? AND direction='in' AND op_read=0", (tg_id,))


def operator_ids() -> list[int]:
    """Telegram-аккаунты операторов, которые уже открывали бота (id запоминаем при первом сообщении)."""
    with _conn() as c:
        return [int(r["value"]) for r in c.execute(
            "SELECT value FROM mini_state WHERE key LIKE 'operator:%'") if str(r["value"]).isdigit()]


# ──────────────────────────────────────────────────────────────────────────
#  Платежи
# ──────────────────────────────────────────────────────────────────────────

def create_payment(tg_id: int, *, pack_id: str, messages: int, amount: int,
                   currency: str, method: str, payload: str, terms_url: str | None = None) -> int:
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO mini_payments (tg_id, pack_id, messages, amount, currency, method, payload, created_at, terms_url)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (tg_id, pack_id, messages, amount, currency, method, payload, _now(), terms_url))
        return int(cur.lastrowid)


def get_payment_by_payload(payload: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM mini_payments WHERE payload=?", (payload,)).fetchone()
        return dict(row) if row else None


def mark_paid(payload: str, *, charge_id: str | None) -> dict | None:
    """Отмечает платёж оплаченным и начисляет сообщения. Идемпотентно: второй
    вызов по тому же платежу (повтор вебхука) ничего не начисляет и вернёт None."""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM mini_payments WHERE payload=?", (payload,)).fetchone()
        if row is None or row["status"] == "paid":
            return None
        changed = c.execute("UPDATE mini_payments SET status='paid', charge_id=?, paid_at=? WHERE id=? AND status!='paid'",
                            (charge_id, _now(), row["id"]))
        if changed.rowcount != 1:
            return None
        c.execute("UPDATE mini_users SET balance=balance+? WHERE tg_id=?",
                  (row["messages"], row["tg_id"]))
        out = dict(row)
        out["status"] = "paid"
    # Счётчики покупок — после закрытия транзакции: mark_paid идемпотентна, сюда мы
    # попадаем только на первом подтверждении платежа, повтор вебхука уходит выше.
    note_purchase(out["tg_id"], out["pack_id"])
    return out


def crypto_orders(statuses: tuple, tg_id: int | None = None, hours: float | None = None) -> list[dict]:
    """Заказы на оплату USDT с нужными статусами (pending, expired…); hours — не старше стольких часов."""
    q = ("SELECT * FROM mini_payments WHERE method='crypto' AND status IN (%s)" % ",".join("?" * len(statuses)))
    args: list = list(statuses)
    if tg_id is not None:
        q += " AND tg_id=?"
        args.append(tg_id)
    if hours is not None:
        q += " AND created_at >= ?"
        args.append((datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat())
    with _conn() as c:
        return [dict(r) for r in c.execute(q + " ORDER BY id", args)]


def crypto_expire(minutes: float) -> int:
    """Неоплаченные заказы старше срока закрываются (сумму ещё можно засчитать позднему переводу)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    with _conn() as c:
        return c.execute("UPDATE mini_payments SET status='expired' WHERE method='crypto' AND status='pending'"
                         " AND created_at < ?", (cutoff,)).rowcount


def has_paid(tg_id: int) -> bool:
    with _conn() as c:
        return c.execute("SELECT 1 FROM mini_payments WHERE tg_id=? AND status='paid' LIMIT 1",
                         (tg_id,)).fetchone() is not None


def list_payments(tg_id: int, limit: int = 50) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT id, pack_id, messages, amount, currency, method, status, created_at, paid_at"
            " FROM mini_payments WHERE tg_id=? AND status IN ('paid','failed')"
            " ORDER BY id DESC LIMIT ?", (tg_id, limit)).fetchall()
        return [dict(r) for r in rows]


# ──────────────────────────────────────────────────────────────────────────
#  Служебное
# ──────────────────────────────────────────────────────────────────────────

def state_get(key: str) -> str | None:
    with _conn() as c:
        row = c.execute("SELECT value FROM mini_state WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None


def state_set(key: str, value: str) -> None:
    with _conn() as c:
        c.execute("INSERT INTO mini_state (key, value) VALUES (?,?)"
                  " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
