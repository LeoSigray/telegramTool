import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from data import miniapp_store as store


class SearchTelemetryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mock = patch.object(store, 'DB_PATH', Path(self.tmp.name)/'db')
        self.mock.start()
        store.init_store()
        with store._conn() as c:
            c.execute("INSERT INTO mini_users(tg_id,channel,channel_kind,channel_status,created_at) VALUES (1,'iOS','topic','ready','now')")

    def tearDown(self):
        self.mock.stop()
        self.tmp.cleanup()

    def new(self, kind='groups'):
        sid = store.create_search(1, kind, {})
        search = store.claim_search()
        assert sid is not None and search is not None
        return sid, search

    def test_sources_publish_live_and_survive_cancel_with_batch_metric(self):
        sid, search = self.new()
        rows = [{'name':str(i), 'url':f'https://t.me/source_{i}'} for i in range(3)]
        store.publish_search_results(sid, rows)
        feed = store.search_feed(1, live=True)
        self.assertEqual(len(feed['groups']), 3)
        self.assertIn('result_key', feed['groups'][0])
        store.cancel_search(1, sid)
        self.assertEqual(len(store.search_feed(1, live=True)['groups']), 3)
        quality = store.search_quality(1, sid)
        self.assertIsNotNone(quality['first_batch_seconds'])
        self.assertEqual(quality['batch_size'], 3)
        store.publish_search_results(sid, rows+rows)
        self.assertEqual(store.search_quality(1, sid)['returned'], 3)

    def test_policy_is_persisted_and_does_not_change_constraints(self):
        sid, search = self.new('people')
        before = dict(search['filters'])
        choice = store.prepare_search_policy(search)
        self.assertEqual(choice['name'], 'focused')
        saved = store.get_search(1, sid)['filters']
        self.assertEqual({k:v for k,v in saved.items() if not k.startswith('_')}, before)
        self.assertEqual(saved['_policy']['version'], 'ordering-v1')

    def test_canceled_started_runs_keep_batches_and_censor_unfinished(self):
        sid, search = self.new()
        store.prepare_search_policy(search)
        rows = [{'name':str(i), 'url':f'https://t.me/source_{i}'} for i in range(3)]
        store.publish_search_results(sid, rows)
        for row in rows:
            store.save_search_feedback(1,sid,store.search_result_key('groups',row),True,'')
        store.cancel_search(1, sid)
        history = store.search_policy_history(search)
        self.assertEqual(len(history), 1)
        self.assertEqual(len(history[0]['ratings']), 3)
        self.assertFalse(history[0]['censored'])
        empty_id, empty = self.new()
        store.prepare_search_policy(empty)
        store.cancel_search(1, empty_id)
        history = store.search_policy_history(empty)
        self.assertEqual(len(history), 2)
        self.assertTrue(history[0]['censored'])
        self.assertIsNone(history[0]['batch_seconds'])
        self.assertGreaterEqual(history[0]['observed_seconds'], 0)
        queued = store.create_search(1, 'groups', {})
        store.cancel_search(1, queued)
        self.assertEqual(len(store.search_policy_history(empty)), 2)

    def test_batch_cancel_records_censoring_once_for_its_owner(self):
        sid, search = self.new()
        store.prepare_search_policy(search)
        store.get_search_batch(2, sid, cancel=True)
        self.assertEqual(store.get_search(1, sid)['status'], 'running')
        store.get_search_batch(1, sid, cancel=True)
        store.get_search_batch(1, sid, cancel=True)
        history = store.search_policy_history(search)
        self.assertIsNotNone(history[0]['observed_seconds'])
        with store._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM mini_search_events WHERE search_id=? AND event='canceled'", (sid,)).fetchone()[0], 1)

    def test_full_batch_ratings_only_and_goal_isolation(self):
        sid, search = self.new()
        store.prepare_search_policy(search)
        rows = [{'name':str(i), 'url':f'https://t.me/source_{i}'} for i in range(3)]
        store.publish_search_results(sid, rows)
        store.finish_search(sid, rows)
        for row in rows[:2]:
            store.save_search_feedback(1,sid,store.search_result_key('groups',row),True,'')
        self.assertEqual(store.search_policy_history(search)[0]['ratings'], [])
        store.save_search_feedback(1,sid,store.search_result_key('groups',rows[2]),False,'')
        self.assertEqual(len(store.search_policy_history(search)[0]['ratings']), 3)
        other = {**search, 'filters':{**search['filters'], 'goal':'другая цель'}}
        self.assertEqual(store.search_policy_history(other), [])
