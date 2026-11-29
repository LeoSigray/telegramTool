import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from api import miniapp_parse as parser


class PeopleModesTest(unittest.TestCase):
    def test_mixed_bypasses_membership_only_for_requests_and_modes_split(self):
        def person(name, kind, count):
            return NS(author=NS(name=name, username=name), kind=kind, confirmed_memberships=count,
                      msg=NS(msg_id=0, date=None, sender_id=1, text=''))
        people = [person('request', 'hot', 0), person('audience', 'warm', 3), person('weak', 'warm', 0)]
        for mode, expected in [('mixed', ['request', 'audience']), ('requests', ['request']), ('audience', ['audience'])]:
            with self.subTest(mode=mode), patch.object(parser.an, 'already_contacted', return_value=set()), patch.object(parser.an, 'is_suppressed', return_value=False):
                items = {}
                parser._collect_people(people, {'id':1, 'filters':{'people_mode':mode, 'requests_only':False, 'min_chats':2}}, items, None)
                self.assertEqual(list(items), expected)


class AudienceFreshnessTest(unittest.TestCase):
    def test_request_age_does_not_remove_audience(self):
        people = [NS(author=NS(name='audience', username='audience'), kind='warm', confirmed_memberships=3,
                     msg=NS(msg_id=0, date=None, sender_id=1, text=''))]
        with patch.object(parser.an, 'already_contacted', return_value=set()), patch.object(parser.an, 'is_suppressed', return_value=False):
            items = {}
            parser._collect_people(people, {'id':1, 'filters':{'people_mode':'mixed', 'freshness_hours':168, 'min_chats':2}}, items, None)
            self.assertEqual(list(items), ['audience'])


class GoalPersistenceTest(unittest.TestCase):
    def test_goal_snapshots_and_feed_are_isolated_by_user_project_and_goal(self):
        import tempfile
        from pathlib import Path
        from data import miniapp_store as store
        with tempfile.TemporaryDirectory() as tmp, patch.object(store, 'DB_PATH', Path(tmp) / 'db'):
            store.init_store()
            with store._conn() as db:
                db.execute("INSERT INTO mini_users(tg_id,channel,channel_kind,channel_status,created_at) VALUES (1,'iOS','topic','ready','now'),(2,'iOS','topic','ready','now')")
            self.assertTrue(hasattr(store, 'set_search_goal'), 'persistent explicit goal API is missing')
            self.assertTrue(store.set_search_goal(1, 'Найти работодателей'))
            first = store.create_search(1, 'people', {})
            store.claim_search()
            store.finish_search(first, [{'username':'same', 'name':'Работодатель'}])
            self.assertEqual(store.get_search(1, first)['filters']['goal'], 'Найти работодателей')
            self.assertTrue(store.set_search_goal(1, 'Найти заказчиков'))
            self.assertEqual(store.search_feed(1)['people'], [])
            self.assertEqual(store.get_search_goal(2), '')
            second = store.create_search(1, 'people', {})
            store.claim_search()
            store.finish_search(second, [{'username':'same', 'name':'Заказчик'}])
            self.assertEqual([p['name'] for p in store.search_feed(1)['people']], ['Заказчик'])
            store.set_search_goal(1, 'Найти работодателей')
            self.assertEqual([p['name'] for p in store.search_feed(1)['people']], ['Работодатель'])
            with store._conn() as db:
                db.execute("UPDATE mini_users SET channel='Android' WHERE tg_id=1")
            self.assertEqual(store.get_search_goal(1), '')


class GoalPipelineTest(unittest.IsolatedAsyncioTestCase):
    async def test_goal_changes_profile_cache_and_generated_query_prompt(self):
        from parsing.smart.settings import Params
        from parsing.smart.profile import Profile, generate_queries
        from parsing.smart import profile as module
        from unittest.mock import AsyncMock, Mock
        a = Params(channel='test')
        b = Params(channel='test')
        a.goal, b.goal = 'Найти работодателей iOS', 'Найти покупателей iOS'
        self.assertNotEqual(a.profile_path(), b.profile_path())
        self.assertNotEqual(a.cache_identity, b.cache_identity)
        pa, pb = Profile(channel='test'), Profile(channel='test')
        pa.goal, pb.goal = a.goal, b.goal
        self.assertNotEqual(pa.hash(), pb.hash())
        pa.offer = 'iOS'
        with patch.object(module, 'llm_complete', AsyncMock(return_value='["iOS вакансии"]')) as llm:
            queries = await generate_queries(pa, True, Mock(), set(), [], n=1)
            self.assertEqual(queries, ['iOS вакансии'])
            self.assertIn(a.goal, llm.call_args.args[0])


class GoalSourcesTest(unittest.IsolatedAsyncioTestCase):
    async def test_goal_drives_discovery_and_rejects_wrong_source_semantics(self):
        from api import miniapp_sources as sources
        from unittest.mock import AsyncMock
        from datetime import datetime, timezone
        ent = NS(id=1, username='ios_jobs', title='iOS вакансии', about='Нанимаем', participants_count=200, megagroup=True)
        calls = []
        class Client:
            async def __call__(self, req):
                calls.append(req)
                return NS(chats=[ent], full_chat=NS(about=ent.about, participants_count=200))
            async def get_messages(self, *args, **kwargs):
                return [NS(date=datetime.now(timezone.utc), message='Ищем iOS разработчика')]
        search = {'kind':'groups', 'project':'iOS', 'filters':{'goal':'Найти работодателей', 'keywords':'iOS', 'source_days':0}}
        from parsing.smart import llm_judge
        with patch.object(llm_judge, 'llm_available', return_value=(True, 'тест')), patch.object(llm_judge, 'llm_complete', AsyncMock(side_effect=['["нанимаем iOS"]', '{"suitable":false}'])) as llm:
            items = {}
            stats = await sources.collect(Client(), search, items, AsyncMock(return_value=[]))
            self.assertTrue(any(getattr(c, 'q', '') == 'нанимаем iOS' for c in calls))
            self.assertEqual(items, {})
            self.assertEqual(stats['misses']['goal'], 1)
            self.assertTrue(all('Найти работодателей' in c.args[0] for c in llm.call_args_list))


class GoalSafetyTest(unittest.TestCase):
    def test_goal_cannot_change_while_old_search_is_active(self):
        import tempfile
        from pathlib import Path
        from data import miniapp_store as store
        with tempfile.TemporaryDirectory() as tmp, patch.object(store, 'DB_PATH', Path(tmp) / 'db'):
            store.init_store()
            with store._conn() as db:
                db.execute("INSERT INTO mini_users(tg_id,channel,channel_kind,channel_status,created_at) VALUES (1,'iOS','topic','ready','now')")
            store.set_search_goal(1, 'Работодатели')
            store.create_search_batch(1, [('people', {})])
            self.assertFalse(store.set_search_goal(1, 'Заказчики'))
            self.assertEqual(store.get_search_goal(1), 'Работодатели')

    def test_goal_vetting_fails_closed_without_lowering_semantic_threshold(self):
        from parsing.smart.run import goal_qualified
        from parsing.smart.settings import Params
        params = Params(channel='test', goal='Найти работодателей')
        self.assertFalse(goal_qualified(None, params))
        self.assertFalse(goal_qualified(NS(role='buyer', topic=0), params))
        self.assertFalse(goal_qualified(NS(role='seller', topic=1), params))
        self.assertTrue(goal_qualified(NS(role='buyer', topic=1), params))
        params.goal = ''
        self.assertTrue(goal_qualified(None, params))

    def test_feedback_ownership_stable_identity_and_quality_metrics(self):
        import tempfile
        from pathlib import Path
        from data import miniapp_store as store
        with tempfile.TemporaryDirectory() as tmp, patch.object(store, 'DB_PATH', Path(tmp) / 'db'):
            store.init_store()
            with store._conn() as db:
                db.execute("INSERT INTO mini_users(tg_id,channel,channel_kind,channel_status,created_at) VALUES (1,'iOS','topic','ready','now')")
            sid = store.create_search(1, 'people', {})
            store.claim_search()
            store.publish_search_people(sid, [{'username':'first', 'user_id':42, 'name':'Первый'}])
            row = store.search_feed(1)['people'][0]
            self.assertIn('result_key', row)
            key = row['result_key']
            self.assertFalse(store.save_search_feedback(2, sid, key, False, 'Не моя роль'))
            self.assertFalse(store.save_search_feedback(1, sid, 'подмена', False, 'Не моя роль'))
            self.assertTrue(store.save_search_feedback(1, sid, key, True, 'Нужная роль'))
            store.publish_search_people(sid, [{'username':'renamed', 'user_id':42, 'name':'Первый'}])
            row = store.search_feed(1)['people'][0]
            self.assertEqual(row['result_key'], key)
            self.assertEqual(row['feedback']['suitable'], True)
            self.assertTrue(store.save_search_feedback(1, sid, key, False, 'Другая задача'))
            metrics = store.search_quality(1, sid)
            self.assertEqual(metrics['rated'], 1)
            self.assertEqual(metrics['suitable'], 0)
            self.assertGreaterEqual(metrics['ttfl_seconds'], 0)
            self.assertIsNone(store.search_quality(2, sid))


if __name__ == '__main__':
    unittest.main()
