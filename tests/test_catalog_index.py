"""Офлайн-контракт индекса кандидатов: SQLite на временных файлах."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from parsing.smart.models import Message, Source
from parsing.smart.store import Store


NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
SINCE = NOW - timedelta(days=7)


class CatalogFallbackTests(unittest.TestCase):
    def test_missing_index_does_not_create_any_files(self):
        from parsing.smart.catalog_index import lookup_source_ids

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.db"
            Store(str(path)).close()
            self.assertEqual(lookup_source_ids(str(path), ["вакансии"], SINCE), [])
            self.assertEqual(list(Path(tmp).iterdir()), [path])


class CatalogIndexTests(unittest.TestCase):
    def setUp(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            try:
                conn.execute("CREATE VIRTUAL TABLE probe USING fts5(text)")
            except sqlite3.OperationalError:
                self.skipTest("SQLite собран без FTS5")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "кеш #1%.db")
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def source(self, chat_id, username="board", kind="group"):
        self.store.upsert_source(Source(chat_id, username=username, kind=kind))

    def message(self, chat_id, msg_id=1, *, text="Вакансии Python", date=NOW, is_post=False):
        self.store.add_messages([Message(chat_id, msg_id, date, 1, "user", text, is_post=is_post)])

    def refresh(self, since=SINCE):
        from parsing.smart.catalog_index import refresh_source_index

        return refresh_source_index(self.path, since)

    def lookup(self, phrases=("вакансии python",), since=SINCE, **kwargs):
        from parsing.smart.catalog_index import lookup_source_ids

        return lookup_source_ids(self.path, phrases, since, **kwargs)

    def test_returns_deduplicated_public_candidates_by_latest_hit_and_id(self):
        self.source(11)
        self.source(22, kind="channel")
        self.source(33)
        self.message(11, date=NOW - timedelta(days=1))
        self.message(11, 2, date=NOW - timedelta(days=2))
        self.message(11, 3, text="свежий нерелевантный пост")
        self.message(22, is_post=True)
        self.message(33)
        self.refresh()
        self.assertEqual(self.lookup(limit=2), [22, 33])
        self.assertEqual(self.lookup(), [22, 33, 11])

    def test_requires_fresh_message_and_public_group_or_channel(self):
        self.source(1)
        self.message(1, date=SINCE - timedelta(seconds=1))
        self.source(2, "")
        self.message(2)
        self.source(3, kind="user")
        self.message(3)
        self.source(4, "invite/only")
        self.message(4)
        self.message(5)  # Нет записи об источнике.
        self.source(6)
        self.message(6, date=SINCE)
        self.refresh(SINCE - timedelta(days=30))
        self.assertEqual(self.lookup(), [6])

    def test_revalidates_current_source_and_message_without_refresh(self):
        for chat_id in range(1, 6):
            self.source(chat_id)
            self.message(chat_id)
        self.refresh()
        self.assertEqual(self.lookup(), [1, 2, 3, 4, 5])
        self.source(1, "")
        self.source(2, kind="user")
        self.store.c.execute("DELETE FROM sources WHERE chat_id=3")
        self.store.c.execute("DELETE FROM messages WHERE source_id=4")
        self.store.c.execute("UPDATE messages SET text='другой текст' WHERE source_id=5")
        self.store.c.commit()
        self.assertEqual(self.lookup(), [])

    def test_refresh_updates_changed_messages_and_removes_expired_or_private_content(self):
        from parsing.smart.catalog_index import index_path

        for chat_id in range(1, 5):
            self.source(chat_id)
            self.message(chat_id, date=SINCE if chat_id == 4 else NOW)
        self.assertEqual(self.refresh(), 4)
        self.store.c.execute("UPDATE messages SET text='вакансии rust' WHERE source_id=1")
        self.store.c.commit()
        self.source(2, "")
        self.message(3, 2, text="вакансии rust")
        self.assertEqual(self.refresh(SINCE + timedelta(days=1)), 4)
        self.assertEqual(self.refresh(SINCE + timedelta(days=1)), 0)
        self.assertEqual(self.lookup(["вакансии rust"]), [1, 3])
        self.assertEqual(self.lookup(), [3])
        with closing(sqlite3.connect(index_path(self.path))) as conn:
            self.assertEqual(conn.execute("SELECT source_id FROM documents ORDER BY source_id").fetchall(),
                             [(1,), (3,), (3,)])

    def test_refresh_reads_committed_cache_while_store_has_pending_write(self):
        self.source(1)
        self.message(1)
        original_schema = self.store.c.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
        self.store.c.execute("UPDATE messages SET text='другой текст' WHERE source_id=1")
        self.assertEqual(self.refresh(), 1)
        self.assertEqual(self.lookup(), [1])
        self.store.c.commit()
        self.assertEqual(self.lookup(), [])
        self.assertEqual(self.refresh(), 1)
        self.assertEqual(self.lookup(["другой текст"]), [1])
        self.assertEqual(self.store.c.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall(),
                         original_schema)

    def test_input_is_literal_and_bounded(self):
        self.source(1)
        self.message(1)
        self.source(2)
        self.message(2, text="python OR вакансии")
        self.refresh()
        self.assertEqual(self.lookup(['python" OR вакансии*']), [2])
        self.assertEqual(self.lookup(['^..."*', 'x' * 10000]), [])
        self.assertEqual(self.lookup(["py*"]), [])
        self.assertEqual(self.lookup([None, 42, "вакансии python"]), [1])
        self.assertEqual(self.lookup(limit=0), [])
        seen = []

        def endless():
            for i in range(1000):
                seen.append(i)
                yield "нетсовпадений"

        self.assertEqual(self.lookup(endless()), [])
        self.assertLess(len(seen), 32)

    def test_unavailable_or_locked_index_is_optional_for_store(self):
        from parsing.smart.catalog_index import index_path

        self.source(1)
        self.message(1)
        self.refresh()
        self.assertEqual(self.lookup(), [1])
        with patch("parsing.smart.catalog_index.sqlite3.connect",
                   side_effect=sqlite3.OperationalError("no such module: fts5")):
            self.assertEqual(self.lookup(), [])
        with closing(sqlite3.connect(index_path(self.path))) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("BEGIN EXCLUSIVE")
            self.assertEqual(self.lookup(), [])
        Path(index_path(self.path)).write_bytes(b"not a sqlite database")
        self.assertEqual(self.lookup(), [])
        self.message(1, 2)
        self.assertEqual(len(self.store.load_messages([1], SINCE)), 2)


if __name__ == "__main__":
    unittest.main()
