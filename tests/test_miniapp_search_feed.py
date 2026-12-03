import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from data import miniapp_store as store


class SearchFeedTest(unittest.TestCase):
    def test_deduplicates_latest_results_without_leaking_other_projects_or_users(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(store, "DB_PATH", Path(temp) / "feed.db"):
            store.init_store()
            with store._conn() as db:
                db.execute("INSERT INTO mini_users(tg_id,channel,channel_kind,created_at) VALUES (1,'тема','topic','now')")
                for owner, project, status, username, display in [(1,'тема','done','Target','Old'), (1,'тема','done','target','New'), (1,'другая','done','foreign','Wrong niche'), (2,'тема','done','other','Wrong owner'), (1,'тема','running','pending','Pending')]:
                    db.execute("INSERT INTO mini_searches(tg_id,kind,project,project_kind,filters,created_at,status,items) VALUES (?,'people',?,'topic','{}','now',?,?)", (owner, project, status, json.dumps([{'name':display,'username':username}])))
            result = store.search_feed(1)
            self.assertEqual(result['people'], [{'search_id': 5, 'id': 0, 'name': 'Pending', 'result_key':store.search_result_key('people', {'username':'pending'})},
                                                {'search_id': 2, 'id': 0, 'name': 'New', 'result_key':store.search_result_key('people', {'username':'target'})}])
            self.assertEqual(result['groups'], [])
            self.assertEqual(result['channels'], [])


    def test_export_is_scoped_deduplicated_and_contains_only_public_fields(self):
        item = {'username': 'Person_Nick', 'name': 'Пользователь', 'description': 'Био', 'user_id': 73,
                'why': 'Внутреннее', 'evidence': {'kind': 'request', 'quote': 'Не для экспорта'}}
        source = {'name': 'Чат', 'url': 'https://t.me/group_nick', 'members': 20, 'description': 'Про чат'}
        legacy = {'name': 'Канал', 'url': 'https://t.me/channel_nick', 'members': 42}
        with tempfile.TemporaryDirectory() as temp, patch.object(store, 'DB_PATH', Path(temp) / 'feed.db'):
            store.init_store()
            with store._conn() as db:
                db.execute("INSERT INTO mini_users(tg_id,channel,channel_kind,created_at) VALUES (1,'тема','topic','now'),(2,'тема','topic','now')")
                rows = [(1, 'people', 'тема', {}, [{**item, 'description': 'Старое био'}]),
                        (1, 'people', 'тема', {}, [item]),
                        (1, 'people', 'тема', {'goal': 'другая'}, [{**item, 'username':'wrong_goal'}]),
                        (1, 'people', 'другая', {}, [{**item, 'username': 'wrong_project'}]),
                        (1, 'groups', 'тема', {}, [source, {'url': 'https://t.me/+PrivateInvite', 'description': 'Закрыто'}]),
                        (1, 'channels', 'тема', {}, [legacy])]
                for owner, kind, project, filters, items in rows:
                    db.execute("INSERT INTO mini_searches(tg_id,kind,project,project_kind,filters,created_at,status,items) "
                               "VALUES (?,?,?,'topic',?,'now','done',?)", (owner, kind, project, json.dumps(filters), json.dumps(items)))
            self.assertEqual(store.search_export(1, 'people'), [{'name': 'Пользователь', 'username': 'Person_Nick',
                             'description': 'Био', 'url': 'https://t.me/Person_Nick'}])
            self.assertEqual(store.search_export(1, 'groups'), [{**source, 'username': 'group_nick'}])
            self.assertEqual(store.search_export(1, 'channels'), [{**legacy, 'username': 'channel_nick', 'description': ''}])
            self.assertEqual(store.search_export(2, 'people'), [])
            self.assertNotIn('username', store.search_feed(1)['people'][0])
            self.assertNotIn('description', store.search_feed(1)['groups'][0])

    def test_people_feed_only_exposes_card_evidence(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(store, "DB_PATH", Path(temp) / "feed.db"):
            store.init_store()
            item = {'name': 'Имя', 'username': 'hidden', 'user_id': 42, 'why': 'Внутреннее объяснение',
                    'evidence': {'kind': 'request', 'quote': 'Ищу разработчика', 'source': 'Чат вакансий',
                                 'at': '2026-11-28T01:02:03+00:00', 'url': 'https://t.me/jobs_chat/5',
                                 'member_chats': 2, 'active_chats': 1, 'internal': 'private'}}
            with store._conn() as db:
                db.execute("INSERT INTO mini_users(tg_id,channel,channel_kind,created_at) VALUES (1,'тема','topic','now')")
                db.execute("INSERT INTO mini_searches(tg_id,kind,project,project_kind,filters,created_at,status,items) "
                           "VALUES (1,'people','тема','topic','{}','now','done',?)", (json.dumps([item]),))
            self.assertEqual(store.search_feed(1)['people'], [{'search_id': 1, 'id': 0, 'name': 'Имя',
                             'result_key':store.search_result_key('people', item),
                             'evidence': {k:v for k,v in item['evidence'].items() if k != 'internal'}}])


    def test_live_people_stay_visible_after_cancel_and_keep_recipient_ids(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(store, "DB_PATH", Path(temp) / "feed.db"):
            store.init_store()
            with store._conn() as db:
                db.execute("INSERT INTO mini_users(tg_id,channel,channel_kind,channel_status,created_at) VALUES (1,'тема','topic','ready','now'), (2,'тема','topic','ready','now')")
            sid = store.create_search(1, 'people', {})
            assert sid is not None
            self.assertEqual(store.claim_search()['id'], sid)
            one = {'username':'first', 'name':'Первый'}
            store.publish_search_people(sid, [one])
            feed = store.search_feed(1, live=True)
            self.assertTrue(feed['search_active'])
            self.assertEqual([p['name'] for p in feed['people']], ['Первый'])
            self.assertEqual(store.search_feed(2, live=True)['people'], [])
            self.assertEqual(store.enqueue_outreach(2, [(sid, 0)], 'Text', 10, free=True), ('missing', 0))
            self.assertEqual(store.enqueue_outreach(1, [(sid, 0)], 'Text', 10, free=True), ('queued', 1))
            store.publish_search_people(sid, [one, {'username':'second', 'name':'Второй'}])
            store.cancel_search(1, sid)
            store.publish_search_people(sid, [one])
            feed = store.search_feed(1, live=True, outreach=True)
            self.assertFalse(feed['search_active'])
            self.assertEqual([(p['id'], p['name']) for p in feed['people']], [(0, 'Первый'), (1, 'Второй')])
            self.assertEqual(store.enqueue_outreach(1, [(sid, 0)], 'Text', 10, free=True), ('duplicate', 0))


class SearchCancelTest(unittest.TestCase):
    def test_cancel_is_owner_scoped_and_terminal(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(store, "DB_PATH", Path(temp) / "cancel.db"):
            store.init_store()
            with store._conn() as db:
                db.execute("INSERT INTO mini_users(tg_id,channel,channel_kind,channel_status,created_at) VALUES (1,'тема','topic','ready','now')")
            sid = store.create_search(1, 'people', {})
            self.assertIsNone(store.cancel_search(2, sid))
            self.assertEqual(store.claim_search()['id'], sid)
            self.assertEqual(store.cancel_search(1, sid), 'canceled')
            store.finish_search(sid, [{'name':'Late result'}])
            store.recover_searches()
            self.assertEqual(store.get_search(1, sid)['status'], 'canceled')
            self.assertIsNone(store.claim_search())
            oid = store.create_search(1, 'groups', {})
            self.assertEqual(store.cancel_search(1, oid), 'canceled')
            self.assertIsNone(store.claim_search())


class SearchBatchTest(unittest.TestCase):
    def test_batch_keeps_all_types_and_cancels_only_outstanding_jobs(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(store, "DB_PATH", Path(temp) / "batch.db"):
            store.init_store()
            store.init_store()
            with store._conn() as db:
                db.execute("INSERT INTO mini_users(tg_id,channel,channel_kind,channel_status,created_at) VALUES (1,'тема','topic','ready','now')")
            specs = [('people', {'min_chats': 3}), ('groups', {'min_members': 50}), ('channels', {'min_members': 500})]
            batch = store.create_search_batch(1, specs)
            self.assertEqual(store.create_search_batch(1, [('groups', {})]), batch)
            self.assertIsNone(store.get_search_batch(2, batch))
            rows = store.get_search_batch(1, batch)
            self.assertEqual([row['kind'] for row in rows], ['people', 'groups', 'channels'])
            self.assertEqual([row['filters']['budget_parts'] for row in rows], [3, 3, 3])
            one = store.claim_search()['id']
            store.finish_search(one, [{'name': 'Result'}])
            store.claim_search()
            self.assertIsNone(store.get_search_batch(2, batch, cancel=True))
            self.assertEqual([row['status'] for row in store.get_search_batch(1, batch, cancel=True)], ['done', 'canceled', 'canceled'])
            self.assertIsNone(store.claim_search())


if __name__ == '__main__':
    unittest.main()
