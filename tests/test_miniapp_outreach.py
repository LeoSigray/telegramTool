import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from data import miniapp_store as store


class OutreachTest(unittest.TestCase):
    def test_queue_is_owned_atomic_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(store, 'DB_PATH', Path(tmp)/'test.db'):
            store.init_store()
            with store._conn() as db:
                db.execute("INSERT INTO mini_users(tg_id,created_at) VALUES (1,'now'),(2,'now')")
                db.execute("INSERT INTO mini_searches(tg_id,kind,project,project_kind,filters,created_at,status,items) VALUES (1,'people','test','topic','{}','now','done',?)", (json.dumps([{'username':'a'},{'username':'b'},{'username':'A'}]),))
            self.assertEqual(store.enqueue_outreach(2, [(1,0)], 'Text', 3, free=True), ('missing', 0))
            self.assertEqual(store.enqueue_outreach(1, [(1,0),(1,2)], 'Text', 3, free=True), ('duplicate', 0))
            self.assertEqual(store.enqueue_outreach(1, [(1,0),(1,1)], 'Text', 1, free=True), ('busy', 0))
            self.assertEqual(store.enqueue_outreach(1, [(1,0),(1,1)], 'Text', 3, free=True), ('queued', 2))
            self.assertEqual(store.enqueue_outreach(1, [(1,1)], 'Text', 3, free=True), ('duplicate', 0))
            with store._conn() as db:
                self.assertEqual([r[0] for r in db.execute('SELECT message_text FROM mini_taps ORDER BY id')], ['Text', 'Text'])
