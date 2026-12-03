"""Быстрые проходы не обходят проверку и не блокируют живой поиск."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from api import miniapp_sources
from parsing.smart import discovery
from parsing.smart.models import Source
from parsing.smart import run
from parsing.smart.profile import Profile
from parsing.smart.settings import Params
from tests.test_smart_parser import FakeClient


class FastLaneIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def params(self, tmp):
        path = Path(tmp)
        return Params(channel="@client_crm", no_llm=True, validate=False, web_search=False,
                      graph=False, members=False, check_contacted=False, radar_continuous=True, max_rounds=1,
                      db_path=str(path / "s.db"), profiles_dir=str(path / "profiles"),
                      out=str(path / "report.xlsx"))

    async def test_empty_live_round_does_not_wait_for_pending_index(self):
        live_started = asyncio.Event()
        index_done = asyncio.Event()
        order = []
        source = Source(chat_id=42, username="public_42", kind="group")
        client = FakeClient()

        async def lookup(_fn, *_args, **_kwargs):
            await live_started.wait()
            index_done.set()
            return [42]

        async def live(_client, _profile, _params, _store, _lex, _log, state, *_args, **_kwargs):
            order.append("live")
            state.round += 1
            live_started.set()
            await index_done.wait()
            return [], []

        async def qualify(_client, ids, *_args):
            self.assertEqual(ids, [42])
            order.append("qualify")
            return [(source, object())]

        async def harvest(_client, wave, *_args):
            self.assertEqual([src.chat_id for src, _ in wave], [42])
            order.append("harvest")
            return {42: 0}

        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, {"MINIAPP_CATALOG_FAST_START": "1"}),
              patch.object(run.asyncio, "to_thread", lookup),
              patch.object(run, "_build_profile", AsyncMock(
                  return_value=Profile(channel="client_crm", search_queries=["CRM"]))),
              patch.object(discovery, "discover_round", live),
              patch.object(discovery, "qualify_indexed_sources", qualify),
              patch("parsing.smart.harvest.harvest", harvest)):
            reported = Mock()
            await asyncio.wait_for(run.run_smart_parse(self.params(tmp), client=client, echo=False,
                                                      handle_signals=False, on_sources=reported), 2)
        self.assertEqual(order, ["live", "qualify", "harvest"])
        self.assertEqual(reported.call_args.args[0], [source])

    async def test_cancel_joins_audience_before_returning_to_account_pool(self):
        audience_started, audience_stopped = asyncio.Event(), asyncio.Event()

        async def audience(_client, _params, store, _log):
            audience_started.set()
            try:
                await asyncio.Future()
            finally:
                # При очистке фоновой задачи кеш ещё доступен.
                store.c.execute("SELECT 1").fetchone()
                audience_stopped.set()

        async def discovery_wait(*_args, **_kwargs):
            await audience_started.wait()
            await asyncio.Future()

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(run, "load_audience", audience),
              patch.object(discovery, "start_discovery", discovery_wait)):
            task = asyncio.create_task(run.run_smart_parse(self.params(tmp), client=FakeClient(),
                                                           echo=False, handle_signals=False))
            try:
                await asyncio.wait_for(audience_started.wait(), 2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(audience_stopped.is_set())


class CatalogCandidateTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_live_public_same_identity_candidates_are_qualified(self):
        state = discovery.DiscoveryState({4})
        log = Mock()
        by_id = {i: Source(chat_id=i, username=f'public_{i}', kind='group') for i in range(1, 5)}
        store = Mock(get_source=Mock(side_effect=by_id.get))
        params = SimpleNamespace(cache_identity='test', source_cap=60)
        changed = Source(chat_id=9, username='public_2', kind='group')
        private = Source(chat_id=3, username='', kind='group')
        entities = {1: by_id[1], 2: changed, 3: private}

        client = SimpleNamespace(get_entity=AsyncMock(side_effect=lambda name: entities[int(name[-1:])]))

        async def qualify(_client, ids, pool, *_args):
            self.assertEqual(ids, [1])
            self.assertEqual(list(state.pool.items), [])
            src, entity = pool.items[1]
            return [(src, entity, SimpleNamespace(y_est=1, topic_share=1))]

        with patch.object(discovery, 'source_from_entity', side_effect=lambda entity: entity), \
             patch.object(discovery, '_qualify', side_effect=qualify):
            candidates = await discovery.qualify_indexed_sources(
                client, [1, 2, 3, 4], state, Mock(), params, store, Mock(), log)
        self.assertEqual([s.chat_id for s, _ in candidates], [1])
        self.assertEqual(state.round, 0)
        self.assertEqual(state.queued_total, 0)
        self.assertEqual([call.args[0] for call in client.get_entity.await_args_list], ['public_1', 'public_2', 'public_3'])


class ParallelSourceDiscoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_telegram_and_youtube_start_without_waiting_for_each_other(self):
        tg_started, yt_started = asyncio.Event(), asyncio.Event()
        search = {'kind':'channels', 'filters':{'keywords':'iOS'}}

        async def telegram(_query):
            tg_started.set()
            await yt_started.wait()
            return SimpleNamespace(chats=[])

        async def youtube(queries):
            self.assertEqual(queries,['iOS'])
            yt_started.set()
            await tg_started.wait()
            return []

        async with asyncio.timeout(1):
            result = await miniapp_sources.collect(telegram, search, {}, youtube)
        self.assertEqual(result['search_errors'], 0)

    async def test_cancel_stops_the_youtube_prefetch(self):
        started, stopped = asyncio.Event(), asyncio.Event()
        search = {'kind':'channels', 'filters':{'keywords':'iOS'}}

        async def telegram(_query):
            await asyncio.Event().wait()

        async def youtube(_queries):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        task = asyncio.create_task(miniapp_sources.collect(telegram, search, {}, youtube))
        try:
            async with asyncio.timeout(1):
                await started.wait()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(stopped.is_set())

    async def test_chat_search_does_not_use_youtube(self):
        telegram = AsyncMock(return_value=SimpleNamespace(chats=[]))
        youtube = AsyncMock()
        search = {'kind':'groups', 'filters':{'keywords':'iOS'}}
        await miniapp_sources.collect(telegram, search, {}, youtube)
        youtube.assert_not_awaited()
