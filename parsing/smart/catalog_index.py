"""Необязательный полнотекстовый индекс кандидатов из кеша публичных источников.

Первичная загрузка: от пользователя приложения из корня проекта один раз выполните
``.venv/bin/python -m parsing.smart.catalog_index data/smart_parser.db --days 30``.
Для обновления вне воркера добавьте в crontab пользователя приложения, заменив пути
на фактические (окно не больше retention_days):

    */15 * * * * cd /home/tg/telegramTool && .venv/bin/python -m parsing.smart.catalog_index data/smart_parser.db --days 30

Команда открывает основной WAL-кеш только на чтение и пишет соседний индекс.
Не публикуйте и не архивируйте индекс: он содержит текст. При очистке основного
кеша удалите индекс отдельно, остановив его обновление. Поиск ничего не создаёт
и не обновляет; новые совпадения видны после очередного обновления.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from itertools import islice
import logging
import os
from pathlib import Path
import re
import sqlite3
from time import monotonic
from typing import Iterable

from .store import iso


_LOG = logging.getLogger(__name__)
_MAX_PHRASES = 16
_MAX_PHRASE_CHARS = 128
_MAX_TOKENS = 8
_MAX_LIMIT = 100
_LOOKUP_SECONDS = 0.1
_WORD = re.compile(r"[^\W_]+")

# Требования к @имени совпадают с проверкой публичности в Mini App. Одна лишь
# непустая строка может быть ссылкой-приглашением, а не публичным именем.
_PUBLIC = """
    s.kind IN ('group', 'channel')
    AND length(s.username) BETWEEN 4 AND 32
    AND substr(s.username, 1, 1) GLOB '[A-Za-z]'
    AND s.username NOT GLOB '*[^A-Za-z0-9_]*'
    AND instr(s.username, char(0)) = 0
"""
_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    is_post INTEGER NOT NULL,
    date TEXT NOT NULL,
    text TEXT NOT NULL,
    UNIQUE (source_id, msg_id, is_post)
);
CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(
    text, content='documents', content_rowid='id', tokenize='unicode61', columnsize=0
);
CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
    INSERT INTO message_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
    INSERT INTO message_fts(message_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE OF text ON documents
WHEN old.text IS NOT new.text BEGIN
    INSERT INTO message_fts(message_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO message_fts(rowid, text) VALUES (new.id, new.text);
END;
"""
_REMOVE = f"""
DELETE FROM documents AS d
WHERE NOT EXISTS (
    SELECT 1 FROM cache.messages AS m JOIN cache.sources AS s ON s.chat_id = m.source_id
    WHERE m.source_id = d.source_id AND m.msg_id = d.msg_id AND m.is_post = d.is_post
      AND m.date >= ? AND m.text <> '' AND {_PUBLIC}
)
"""
_UPSERT = f"""
INSERT INTO documents (source_id, msg_id, is_post, date, text)
SELECT m.source_id, m.msg_id, m.is_post, m.date, m.text
FROM cache.sources AS s
CROSS JOIN cache.messages AS m ON m.source_id = s.chat_id
WHERE {_PUBLIC} AND m.date >= ? AND m.text <> ''
  AND m.msg_id IS NOT NULL AND m.is_post IN (0, 1)
ON CONFLICT(source_id, msg_id, is_post) DO UPDATE SET date = excluded.date, text = excluded.text
WHERE documents.date IS NOT excluded.date OR documents.text IS NOT excluded.text
"""
_LOOKUP = f"""
SELECT s.chat_id
FROM message_fts
CROSS JOIN documents AS d ON d.id = message_fts.rowid
CROSS JOIN cache.sources AS s ON s.chat_id = d.source_id
CROSS JOIN cache.messages AS m
    ON m.source_id = d.source_id AND m.msg_id = d.msg_id AND m.is_post = d.is_post
WHERE message_fts MATCH ? AND m.date >= ? AND m.text = d.text AND {_PUBLIC}
GROUP BY s.chat_id
ORDER BY MAX(m.date) DESC, s.chat_id
LIMIT ?
"""


def index_path(db_path: str) -> Path:
    """Путь к отдельной, пересоздаваемой копии индекса (не основной кеш)."""
    return Path(f"{Path(db_path).resolve()}.source-fts-v1")


def _cache_uri(db_path: str) -> str:
    return Path(db_path).resolve().as_uri() + "?mode=ro"


def refresh_source_index(db_path: str, since: datetime) -> int:
    """Обновить индекс с указанной даты. Возвращает число изменённых записей.

    Читает согласованный снимок кеша; FTS обновляется только для изменённых
    сообщений. Запускать вне пользовательского запроса. Ошибки видны вызывающему.
    """
    path = index_path(db_path)
    if not Path(db_path).is_file():
        raise FileNotFoundError(db_path)
    try:
        # В индексе хранится копия текста: не расширяем доступ к кешу.
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        if path.is_symlink() or path.samefile(db_path):
            raise ValueError("Индекс должен быть отдельным файлом") from None
    cutoff = iso(since)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1.0)) as conn, conn:
        conn.execute("ATTACH DATABASE ? AS cache", (_cache_uri(db_path),))
        conn.execute("PRAGMA main.secure_delete = ON")
        # Изменения документов и FTS публикуются одновременно, включая первый запуск.
        conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
        secure_fts = sqlite3.sqlite_version_info >= (3, 42, 0)
        if secure_fts:
            conn.execute("INSERT INTO message_fts(message_fts, rank) VALUES ('secure-delete', 1)")
        removed = conn.execute(_REMOVE, (cutoff,)).rowcount
        changed = conn.execute(_UPSERT, (cutoff,)).rowcount
        if not secure_fts and (removed or changed):
            # Старые версии откладывают удаление токенов до слияния FTS-сегментов.
            conn.execute("INSERT INTO message_fts(message_fts) VALUES ('optimize')")
        return removed + changed


def _match_expression(phrases: Iterable[str]) -> str:
    terms = []
    for phrase in islice(phrases, _MAX_PHRASES):
        if not isinstance(phrase, str) or len(phrase) > _MAX_PHRASE_CHARS:
            continue
        tokens = _WORD.findall(phrase)
        if 0 < len(tokens) <= _MAX_TOKENS:
            terms.append(f'"{" ".join(tokens)}"')
    return " OR ".join(dict.fromkeys(terms))


def lookup_source_ids(db_path: str, phrases: Iterable[str], since: datetime, *, limit: int = 8) -> list[int]:
    """Номинирует источники (не карточки): по свежему совпадению, затем по chat_id.

    Фразы объединяются через OR; внутри фразы — последовательность целых токенов.
    Отсутствие кандидатов или недоступность индекса не заменяют обычный поиск.
    """
    if limit <= 0 or not (expression := _match_expression(phrases)):
        return []
    try:
        path = index_path(db_path)
        if not path.is_file():
            return []
        deadline = monotonic() + _LOOKUP_SECONDS
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.02)) as conn:
            conn.set_progress_handler(lambda: monotonic() >= deadline, 2000)
            conn.execute("ATTACH DATABASE ? AS cache", (_cache_uri(db_path),))
            conn.execute("PRAGMA query_only = ON")
            # Сверяем источник и текст с актуальным кешем, даже если индекс устарел.
            return [row[0] for row in conn.execute(_LOOKUP, (expression, iso(since), min(limit, _MAX_LIMIT)))]
    except (sqlite3.Error, OSError, RuntimeError) as exc:
        _LOG.debug("Индекс кандидатов недоступен: %s", type(exc).__name__)
        return []


def main() -> None:
    parser = argparse.ArgumentParser(description="Обновить локальный FTS5-индекс кандидатов")
    parser.add_argument("db_path", help="Путь к SQLite-кешу умного парсера")
    parser.add_argument("--days", type=int, default=30, help="Окно индекса в днях (по умолчанию 30)")
    args = parser.parse_args()
    if not 1 <= args.days <= 3650:
        parser.error("--days должен быть от 1 до 3650")
    try:
        changed = refresh_source_index(args.db_path, datetime.now(timezone.utc) - timedelta(days=args.days))
    except (sqlite3.Error, OSError, ValueError) as exc:
        parser.exit(1, f"Не удалось обновить индекс: {exc}\n")
    print(f"Обновлён индекс кандидатов; изменений: {changed}")


if __name__ == "__main__":
    main()
