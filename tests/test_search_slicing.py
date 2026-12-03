import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from api import miniapp_parse as parser
from data import miniapp_store as store


class SearchSlicingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1000.0
        self.enterContext(patch.object(store, '_search_clock', side_effect=lambda: self.now))
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(store, 'DB_PATH', Path(tmp) / 'search.db'))
        self.enterContext(patch.object(parser, 'search_flow', return_value=True))
        self.enterContext(patch.object(parser.pool, 'clients', {'test': object()}))
        self.enterContext(patch.object(parser.health, 'is_available', return_value=True))
        self.enterContext(patch.dict(parser.os.environ, {'MINIAPP_PARSE_ACCOUNT': 'test'}))
        self.enterContext(patch.object(parser, 'IDLE_SEC', .01))
        store.init_store()

    def enqueue(self, tg_id, *kinds):
        store.upsert_user(tg_id, username=f'user{tg_id}', first_name='Test', last_name=None)
        store.set_channel_building(tg_id, f'topic {tg_id}', 'topic')
        store.set_channel_ready(tg_id, 'Description')
        batch = store.create_search_batch(tg_id, [(kind, {'language': 'ru', 'keywords': ''}) for kind in kinds])
        assert batch is not None
        return batch

    def row(self, tg_id, search_id):
        row = store.get_search(tg_id, search_id)
        assert row is not None
        return row

    def claim(self, search_id):
        search = store.claim_search()
        assert search is not None
        self.assertEqual(search['id'], search_id)
        return search

    def test_existing_database_migrates_without_losing_queued_search(self):
        legacy_db = Path(store.DB_PATH).with_name('legacy.db')
        with patch.object(store, 'DB_PATH', legacy_db):
            with closing(sqlite3.connect(legacy_db)) as conn, conn:
                conn.execute("CREATE TABLE mini_searches (id INTEGER PRIMARY KEY, tg_id INTEGER NOT NULL,"
                             " kind TEXT NOT NULL, project TEXT NOT NULL, project_kind TEXT NOT NULL,"
                             " filters TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',"
                             " items TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, batch_id INTEGER)")
                conn.execute("INSERT INTO mini_searches VALUES (1,1,'people','topic','topic','{}','queued',"
                             " '[{\"username\":\"saved_user\"}]','2026-01-01',1)")
            store.init_store()
            store.init_store()
            migrated = self.claim(1)
            self.assertIsNone(migrated['remaining_seconds'])
            self.assertEqual(migrated['items'], [{'username': 'saved_user'}])

    async def test_next_people_job_runs_after_completed_pass_while_first_is_cooling(self):
        first = self.enqueue(1, 'people')
        second = self.enqueue(2, 'people')
        started = asyncio.Queue()
        release = asyncio.Event()

        async def find(user, need, *, search, items):
            with parser._lease_client(set()) as picked:
                assert picked is not None
                self.assertEqual(picked[0], 'test')
                started.put_nowait(search['id'])
                if search['id'] == first:
                    await release.wait()
                    items['saved_user'] = {'username': 'saved_user'}
                    store.publish_search_people(first, list(items.values()))
                else:
                    await asyncio.Future()

        with patch.object(parser, 'find_people', side_effect=find):
            worker = asyncio.create_task(parser.worker_loop())
            try:
                self.assertEqual(await asyncio.wait_for(started.get(), 1), first)
                self.assertEqual(self.row(2, second)['status'], 'queued')
                release.set()
                self.assertEqual(await asyncio.wait_for(started.get(), 1), second)
                cooled = self.row(1, first)
                self.assertEqual(cooled['status'], 'queued')
                self.assertEqual(cooled['items'], [{'username': 'saved_user'}])
                self.assertTrue(store.search_feed(1, live=True)['search_active'])
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        self.assertFalse(parser._busy_clients)

    async def test_resumes_same_search_with_published_items_policy_and_remaining_budget(self):
        sid = self.enqueue(1, 'people', 'groups')
        minutes = []

        async def parse(params, *, on_found, **kwargs):
            minutes.append(params.max_minutes)
            names = ('First_user',) if len(minutes) == 1 else ('FIRST_USER', 'second_user')
            on_found([NS(kind='warm', msg=NS(sender_id=i, date=None, msg_id=0),
                         author=NS(name=name, username=name)) for i, name in enumerate(names, 1)])

        with (patch.object(parser.pool, 'clients', {'test': AsyncMock()}),
              patch.object(parser, 'run_smart_parse', side_effect=parse),
              patch.object(parser, '_flood_seconds', return_value=0),
              patch.object(parser.an, 'already_contacted', return_value=set()),
              patch.object(parser.an, 'is_suppressed', return_value=False)):
            await parser._run_cancelable_search(self.claim(sid))
            saved = self.row(1, sid)
            parts_budget = parser.SEARCH_MINUTES * 60 / 2
            self.assertLessEqual(saved['remaining_seconds'], parts_budget - parser.PEOPLE_PASS_PAUSE_SEC)

            # Чаты могут стартовать, пока поиск людей ждёт; восстановление не сбрасывает паузу.
            group = self.claim(sid + 1)
            self.assertEqual(group['kind'], 'groups')
            store.finish_search(group['id'], [])
            store.recover_searches()
            self.assertIsNone(store.claim_search())

            self.now = saved['ready_at'] + 1000  # уже готов, но долго ждал свободного аккаунта
            self.claim(sid)
            store.recover_searches()   # авария посреди прохода: повторяем только незавершённый проход
            resumed = self.claim(sid)
            self.assertEqual(resumed['remaining_seconds'], saved['remaining_seconds'])
            self.assertEqual(resumed['filters']['_policy'], saved['filters']['_policy'])
            await parser._run_cancelable_search(resumed)

        self.assertEqual(minutes, [parts_budget / 60, saved['remaining_seconds'] / 60])
        self.assertEqual([item['username'] for item in self.row(1, sid)['items']], ['first_user', 'second_user'])
        with closing(store._conn()) as conn:
            phases = [row[0] for row in conn.execute(
                "SELECT event FROM mini_search_events WHERE search_id=?"
                " AND event IN ('started','paused','resumed') ORDER BY rowid", (sid,))]
        self.assertEqual(phases, ['started', 'paused', 'resumed', 'resumed', 'paused'])

    async def test_ready_resume_is_not_starved_by_new_arrivals(self):
        sid = self.enqueue(1, 'people')
        with patch.object(parser, 'find_people', new_callable=AsyncMock):
            await parser._run_cancelable_search(self.claim(sid))
        self.now += 1
        waiting = self.enqueue(2, 'people')
        self.now = self.row(1, sid)['ready_at'] + 1
        newer = self.enqueue(3, 'people')
        self.claim(waiting)
        store.finish_search(waiting, [])
        self.claim(sid)
        store.finish_search(sid, [])
        self.claim(newer)

    async def test_empty_pass_remains_live_until_budget_then_finishes_without_account(self):
        sid = self.enqueue(1, 'people')
        with (patch.object(parser, '_search_minutes', return_value=.1),
              patch.object(parser, 'find_people', new_callable=AsyncMock) as find):
            await parser._run_cancelable_search(self.claim(sid))
        find.assert_awaited_once()
        queued = self.row(1, sid)
        self.assertEqual(queued['status'], 'queued')
        self.assertEqual(queued['remaining_seconds'], 0)
        self.assertIsNone(store.claim_search())
        store.finish_cooled_people_searches()
        self.assertEqual(self.row(1, sid)['status'], 'queued')

        self.now = queued['ready_at']
        with patch.object(parser.pool, 'clients', {}):
            worker = asyncio.create_task(parser.worker_loop())
            try:
                async with asyncio.timeout(1):
                    while self.row(1, sid)['status'] == 'queued':
                        await asyncio.sleep(.01)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(self.row(1, sid)['status'], 'done')

    async def test_cancel_during_pause_keeps_results_and_never_resumes(self):
        sid = self.enqueue(1, 'people')
        search = self.claim(sid)
        items = [{'username': 'saved_user'}]
        store.publish_search_people(sid, items)
        with patch.object(parser, 'find_people', new_callable=AsyncMock):
            await parser._run_cancelable_search(search)
        store.get_search_batch(1, sid, cancel=True)
        # Запоздалая запись от старого прогона не может изменить отменённую задачу.
        store.requeue_people_search(sid, 0, pause=0)
        self.now += parser.PEOPLE_PASS_PAUSE_SEC + 1
        store.recover_searches()
        store.finish_cooled_people_searches()
        self.assertIsNone(store.claim_search())
        self.assertEqual(self.row(1, sid)['status'], 'canceled')
        self.assertEqual(self.row(1, sid)['items'], items)
