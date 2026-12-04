import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

from telethon.errors import FrozenMethodInvalidError
from telethon.tl.functions.contacts import SearchRequest

from api import miniapp_parse as parser
from data import miniapp_store as store


class SourceAccountFailoverTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(store, 'DB_PATH', tmp / 'test.db'))
        self.enterContext(patch.object(parser, 'OUT_DIR', str(tmp)))
        self.enterContext(patch.object(parser.health, 'is_available', return_value=True))
        self.enterContext(patch.object(parser.an, 'sends_last_hours', return_value=0))
        self.enterContext(patch.object(parser, '_busy_clients', set()))
        self.enterContext(patch.dict(parser.os.environ, {'MINIAPP_PARSE_ACCOUNT': 'frozen'}))
        store.init_store()
        self.user = {'tg_id': 1, 'channel': 'Дизайн', 'channel_kind': 'topic'}
        self.search = {'id': 42, 'kind': 'groups', 'project': 'Дизайн', 'project_kind': 'topic',
                       'filters': {'keywords': 'дизайн, работа, вакансии, чертежи, студии'},
                       'deadline_at': 12345}

    async def test_freeze_keeps_requested_phrases_and_finishes_on_free_search_worker(self):
        first = N(id=10, username='design_jobs', title='Дизайн', megagroup=True,
                  about='Обсуждения', participants_count=100)
        fresh_entity = N(**{**vars(first), 'about': 'Актуальное описание'})
        calls = []

        async def frozen_rpc(request):
            self.assertEqual(parser._busy_clients, {'frozen', 'busy'})
            self.assertIsInstance(request, SearchRequest)
            calls.append(('frozen', request.q))
            if request.q == 'дизайн':
                return N(chats=[first])
            raise FrozenMethodInvalidError(request)

        async def healthy_rpc(request):
            self.assertEqual(parser._busy_clients, {'healthy', 'busy'})
            self.assertIsInstance(request, SearchRequest)
            calls.append(('healthy', request.q))
            return N(chats=[])

        frozen = AsyncMock(side_effect=frozen_rpc)
        healthy = AsyncMock(side_effect=healthy_rpc)
        healthy.get_entity.return_value = fresh_entity
        healthy.get_messages.return_value = []
        busy = AsyncMock(side_effect=AssertionError('Занятый аккаунт нельзя взять'))
        parser._busy_clients.add('busy')
        with (patch.object(parser.pool, 'clients', {'frozen': frozen, 'healthy': healthy, 'busy': busy}),
              patch.object(store, 'publish_search_results') as publish):
            items = {}
            stats = await parser._find_sources(self.user, self.search, items)
            assert stats is not None
            self.assertEqual(calls, [('frozen', 'дизайн'), ('frozen', 'работа'), ('healthy', 'работа'),
                                     ('healthy', 'вакансии'), ('healthy', 'чертежи'), ('healthy', 'студии')])
            self.assertEqual(items['design_jobs']['description'], 'Актуальное описание')
            healthy.get_entity.assert_awaited_once_with('design_jobs')
            healthy.get_messages.assert_awaited_once_with(fresh_entity, limit=12)
            publish.assert_called_once_with(42, list(items.values()))
            self.assertEqual(stats['search_errors'], 0)
            self.assertEqual(parser._available_clients(set()), ['healthy'])
        self.assertEqual(parser._busy_clients, {'busy'})

    async def test_no_backup_sends_only_one_request_to_frozen_session(self):
        frozen = AsyncMock(side_effect=FrozenMethodInvalidError(None))
        with patch.object(parser.pool, 'clients', {'frozen': frozen}):
            with self.assertRaises(RuntimeError):
                await parser._find_sources(self.user, self.search, {})
            self.assertEqual(frozen.await_count, 1)
            self.assertEqual(frozen.await_args_list[0].args[0].q, 'дизайн')
            self.assertEqual(parser._available_clients(set()), [])
        self.assertEqual(parser._busy_clients, set())

    async def test_source_discovered_before_freeze_keeps_its_place_at_inspection_limit(self):
        def group(i):
            return N(id=i, username=f'design_{i:02}', title='Дизайн', megagroup=True,
                     about='Обсуждения', participants_count=100 if i == 0 else 1)

        self.search['filters']['min_members'] = 100

        async def frozen_rpc(request):
            if request.q == 'дизайн':
                return N(chats=[group(0)])
            raise FrozenMethodInvalidError(request)

        frozen = AsyncMock(side_effect=frozen_rpc)
        healthy = AsyncMock(side_effect=lambda req: N(chats=[group(i) for i in range(1, 37)]
                                                       if req.q == 'работа' else []))
        healthy.get_entity.return_value = group(0)
        healthy.get_messages.return_value = []
        items = {}
        with patch.object(parser.pool, 'clients', {'frozen': frozen, 'healthy': healthy}):
            await parser._find_sources(self.user, self.search, items)
        self.assertEqual(list(items), ['design_00'])

    async def test_youtube_pending_work_survives_account_change(self):
        self.search['kind'] = 'channels'
        youtube_started, backup_called = asyncio.Event(), asyncio.Event()

        async def youtube(_queries):
            youtube_started.set()
            await backup_called.wait()
            return []

        async def first_rpc(request):
            await youtube_started.wait()
            raise FrozenMethodInvalidError(request)

        async def backup_rpc(_request):
            backup_called.set()
            return N(chats=[])

        finder = N(run=AsyncMock(side_effect=youtube), blocked=False)
        with (patch.object(parser.pool, 'clients', {'frozen': AsyncMock(side_effect=first_rpc),
                                                   'healthy': AsyncMock(side_effect=backup_rpc)}),
              patch('parsing.smart.store.Store'), patch('parsing.smart.youtube.YouTubeFinder', return_value=finder)):
            await asyncio.wait_for(parser._find_sources(self.user, self.search, {}), 2)
        finder.run.assert_awaited_once()

    async def test_quarantine_survives_cancel_during_youtube_cleanup(self):
        self.search['kind'] = 'channels'
        youtube_started, cleanup_started = asyncio.Event(), asyncio.Event()

        async def youtube(_queries):
            youtube_started.set()
            try:
                await asyncio.Future()
            finally:
                cleanup_started.set()
                await asyncio.Future()

        async def first_rpc(request):
            await youtube_started.wait()
            raise FrozenMethodInvalidError(request)

        finder = N(run=AsyncMock(side_effect=youtube), blocked=False)
        with (patch.object(parser.pool, 'clients', {'frozen': AsyncMock(side_effect=first_rpc)}),
              patch('parsing.smart.store.Store'), patch('parsing.smart.youtube.YouTubeFinder', return_value=finder)):
            task = asyncio.create_task(parser._find_sources(self.user, self.search, {}))
            try:
                await asyncio.wait_for(cleanup_started.wait(), 2)
                self.assertEqual(parser._available_clients(set()), [])
                self.assertEqual(parser._busy_clients, set())
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertTrue(store.state_get('parse_frozen:frozen'))
            store.state_set('parse_frozen:frozen', '')  # Снятие оператором после проверки.
            self.assertEqual(parser._available_clients(set()), ['frozen'])

    async def test_youtube_hits_stay_outside_telegram_limit_during_failover(self):
        self.search['kind'] = 'channels'

        def channel(i):
            return N(id=i, username=f'design_{i:02}', title='Дизайн', broadcast=True, participants_count=100)

        async def rpc(request):
            if isinstance(request, SearchRequest):
                return N(chats=[channel(i) for i in range(1, 37)] if request.q == 'дизайн' else [])
            return N(full_chat=N(about='Дизайн', participants_count=100 if request.channel.id >= 90 else 1))

        async def resolve_frozen(name):
            if name == 'design_90':
                return channel(90)
            raise FrozenMethodInvalidError(None)

        frozen, healthy = AsyncMock(side_effect=rpc), AsyncMock(side_effect=rpc)
        frozen.get_entity.side_effect = resolve_frozen
        healthy.get_entity.side_effect = lambda name: channel(int(name.split('_')[-1]))
        frozen.get_messages.return_value = healthy.get_messages.return_value = []
        finder = N(run=AsyncMock(return_value=['design_90', 'design_91']), blocked=False)
        items = {}
        self.search['filters']['min_members'] = 50
        with (patch.object(parser.pool, 'clients', {'frozen': frozen, 'healthy': healthy}),
              patch('parsing.smart.store.Store'), patch('parsing.smart.youtube.YouTubeFinder', return_value=finder)):
            await parser._find_sources(self.user, self.search, items)
        self.assertIn('design_90', items)
        self.assertIn('design_91', items)
