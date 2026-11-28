import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from api import miniapp_parse as parser
from data import miniapp_store as store


class ParallelSearchTest(unittest.IsolatedAsyncioTestCase):
    async def test_three_types_run_together_on_distinct_accounts(self):
        await self.check_parallel(3)

    async def test_two_accounts_leave_third_type_queued(self):
        await self.check_parallel(2)

    async def test_one_account_leaves_other_types_queued(self):
        await self.check_parallel(1)

    async def check_parallel(self, capacity):
        accounts = {f'a{i}': object() for i in range(capacity)}
        kinds = ('people', 'groups', 'channels')
        started = asyncio.Queue()
        release = {kind: asyncio.Event() for kind in kinds}

        async def run(search):
            kind = search['kind']
            with parser._lease_client(set()) as picked:
                assert picked is not None
                started.put_nowait((kind, picked[0]))
                await release[kind].wait()
                store.finish_search(search['id'], [])

        with tempfile.TemporaryDirectory() as tmp, patch.object(store, 'DB_PATH', Path(tmp) / 'test.db'), \
                patch.object(parser.pool, 'clients', accounts), patch.object(parser, 'search_flow', return_value=True), \
                patch.object(parser.health, 'is_available', return_value=True), \
                patch.object(parser.an, 'sends_last_hours', return_value=0), \
                patch.object(parser, '_run_cancelable_search', side_effect=run), patch.object(parser, 'IDLE_SEC', .02), \
                patch.dict(parser.os.environ, {'MINIAPP_PARSE_ACCOUNT': 'a0'}):
            store.init_store()
            store.upsert_user(1, username='test', first_name='Test', last_name=None)
            store.set_channel_building(1, 'тема', 'topic')
            store.set_channel_ready(1, 'Описание')
            batch = store.create_search_batch(1, [(kind, {}) for kind in kinds])
            assert batch is not None
            worker = asyncio.create_task(parser.worker_loop())
            try:
                active = [await asyncio.wait_for(started.get(), 1) for _ in range(capacity)]
                self.assertEqual([kind for kind, _ in active], list(kinds[:capacity]))
                self.assertEqual(len({name for _, name in active}), capacity)
                rows = store.get_search_batch(1, batch)
                assert rows is not None
                self.assertEqual([r['status'] for r in rows], ['running'] * capacity + ['queued'] * (3 - capacity))
                if capacity == 1:
                    release['people'].set()
                    self.assertEqual(await asyncio.wait_for(started.get(), 1), ('groups', 'a0'))
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            self.assertFalse(parser._busy_clients)
