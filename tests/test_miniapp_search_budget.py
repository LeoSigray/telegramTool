import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from api import miniapp_parse as parser
from data import miniapp_store as store
from parsing.smart.interest import confirmed_memberships
from parsing.smart.models import Message, Source
from datetime import datetime, timezone


class SearchBudgetTest(unittest.IsolatedAsyncioTestCase):
    def test_warm_has_source_without_quote_and_direct_request_keeps_full_text(self):
        text = 'Первая строка\n' + 'Детали ' * 90 + 'конец'
        msg = Message(1, 5, datetime.now(timezone.utc), 2, 'user', text)
        candidate = NS(kind='warm', msg=msg, source=Source(chat_id=1, username='public_chat'))
        evidence = parser._lead_evidence(candidate)
        self.assertEqual((evidence['kind'], evidence['source_url'], evidence['target_communities']),
                         ('activity', 'https://t.me/public_chat', 1))
        self.assertNotIn('quote', evidence)
        candidate.target_communities = 2
        self.assertNotIn('source_url', parser._lead_evidence(candidate))
        candidate.kind = 'hot'
        self.assertEqual(parser._lead_evidence(candidate)['quote'], text)
        candidate.source = Source(chat_id=1)
        self.assertNotIn('quote', parser._lead_evidence(candidate))

    def test_graph_counts_confirmed_discussions_once(self):
        sources = {1: NS(kind="group"), 2: NS(kind="channel", linked_chat_id=1),
                   3: NS(kind="group"), 4: NS(kind="channel", linked_chat_id=0)}
        self.assertEqual(confirmed_memberships({1, 2, 3, 4, 7}, sources), 2)

    def test_activity_alone_does_not_pass_membership_filter(self):
        params = {"id": 4, "filters": {"requests_only": False, "min_chats": 2}}
        def person(username, memberships):
            return NS(author=NS(name=username, username=username), msg=NS(date=None, msg_id=0, sender_id=1),
                      kind="warm", chats_member=0, chats_active=3, confirmed_memberships=memberships)
        items = {}
        with patch.object(parser.an, 'already_contacted', return_value=set()), patch.object(parser.an, 'is_suppressed', return_value=False):
            parser._collect_people([person('activity', 0), person('member', 2)], params, items, 5)
        self.assertEqual(list(items), ['member'])
        self.assertEqual(items['member']['evidence']['confirmed_memberships'], 2)

    async def test_saved_sources_are_enqueued_before_discovery_with_same_identity(self):
        from parsing.smart.discovery import saved_seed_queue
        sources = [Source(chat_id=n, username=f'group_{n}') for n in (1, 2, 3)]
        state = NS(seeds={s.chat_id: {'src': s, 'saved': True} for s in sources}, queued_total=0,
                   pool=NS(_geo_ok=Mock(side_effect=(True, False, True)), add=Mock(return_value=True)))
        client = NS(get_entity=AsyncMock(side_effect=(NS(id=1), NS(id=999))))
        result = await saved_seed_queue(client, state, NS(source_cap=3), Mock())
        self.assertEqual([src.chat_id for src, _ in result], [1])
        self.assertEqual(state.queued_total, 1)
        self.assertFalse(state.seeds[1]['saved'])
        self.assertEqual(client.get_entity.await_count, 2)

    async def test_telegram_keyword_round_runs_with_youtube_enabled(self):
        from parsing.smart import discovery as d
        from parsing.smart.settings import Params
        params = Params(channel='topic-1', web_search=True, search_messages=False)
        ctx = d.DiscoveryState(set())
        client = AsyncMock(return_value=NS(chats=[]))
        with (patch.object(d, '_web_candidates', new_callable=AsyncMock) as web,
              patch.object(d, '_pause', new_callable=AsyncMock)):
            queue, _ = await d.discover_round(client, NS(), params, NS(catalog=Mock(return_value=[])),
                                              NS(), Mock(), ctx, ['вакансии iOS'], via_web=False)
        self.assertEqual(queue, [])
        web.assert_not_called()
        self.assertEqual(client.await_args.args[0].q, 'вакансии iOS')

    async def test_active_people_pass_keeps_items_on_external_timeout(self):
        search = {'id': 8, 'tg_id': 1, 'kind': 'people', 'project': 'тема',
                  'project_kind': 'topic', 'filters': {}, 'items': [{'username': 'saved_user'}]}

        async def running_pass(*args, **kwargs):
            await asyncio.Future()

        with patch.object(parser, '_search_minutes', return_value=.0005), \
                patch.object(parser, 'find_people', side_effect=running_pass) as find, \
                patch.object(store, 'finish_search') as finish:
            job = asyncio.create_task(parser._run_search(search))
            await asyncio.sleep(0)
            self.assertFalse(job.done())
            finish.assert_not_called()
            await job
            find.assert_awaited_once()
            finish.assert_called_once_with(8, search['items'])

    async def test_stopping_active_people_pass_requeues_without_finishing(self):
        search = {'id': 9, 'tg_id': 1, 'kind': 'people', 'project': 'тема',
                  'project_kind': 'topic', 'filters': {}, 'items': []}

        async def running_pass(*args, **kwargs):
            await asyncio.Future()

        with patch.object(parser, 'find_people', side_effect=running_pass) as find, \
                patch.object(store, 'requeue_people_search') as requeue, \
                patch.object(store, 'finish_search') as finish:
            job = asyncio.create_task(parser._run_search(search))
            await asyncio.sleep(0)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
            find.assert_awaited_once()
            requeue.assert_called_once()
            self.assertEqual(requeue.call_args.args[0], 9)
            self.assertLess(requeue.call_args.args[1], parser.SEARCH_MINUTES * 60)
            self.assertEqual(requeue.call_args.kwargs, {'pause': 0})
            finish.assert_not_called()

    def test_radar_collects_more_than_five_unique_people(self):
        search = {'id': 4, 'filters': {'requests_only': False, 'min_chats': 0}}
        found = [NS(author=NS(name=f'test{i}', username=f'test{i}'),
                    msg=NS(date=None, msg_id=0, sender_id=i), kind='warm') for i in range(8)]
        items = {}
        with patch.object(parser.an, 'already_contacted', return_value=set()), patch.object(parser.an, 'is_suppressed', return_value=False):
            parser._collect_people(found, search, items, None)
            parser._collect_people(found, search, items, None)
        self.assertEqual(len(items), 8)

    async def test_people_read_window_handles_old_clients_and_explicit_freshness(self):
        cases = [({'days': 1, 'freshness_hours': 0}, 30),
                 ({'days': 1, 'freshness_hours': 24}, 1),
                 ({'days': 1, 'freshness_hours': 168}, 7),
                 ({'days': 3}, 3)]
        with patch.object(parser, 'DAYS', 30):
            for filters, expected in cases:
                self.assertEqual(parser._people_read_days(filters), expected)
        with patch.object(parser, 'DAYS', 45):
            self.assertEqual(parser._people_read_days({'days': 1, 'freshness_hours': 0}), 45)

    async def test_policy_keeps_same_harvest_mode_for_both_orders(self):
        from contextlib import nullcontext
        from parsing.smart.settings import Params
        for strategy, discovery_first in (('focused', False), ('expanded', True)):
            params = Params(channel='test')
            search = {'id':1, 'kind':'people', 'filters':{'brief':'', 'keywords':'',
                      'language':'ru', '_policy':{'name':strategy}}}
            with patch.object(parser, '_lease_client', return_value=nullcontext(('test', AsyncMock()))), \
                    patch.object(parser, '_params', return_value=params), \
                    patch.object(parser, '_flood_seconds', return_value=0), \
                    patch.object(parser, 'run_smart_parse', new_callable=AsyncMock):
                await parser.find_people({'tg_id':1}, 5, search=search, items={})
            self.assertTrue(params.prioritize_saved_sources)
            self.assertEqual(getattr(params, 'discovery_first', False), discovery_first)

    async def test_recovered_sources_keep_already_published_cards(self):
        for kind in ('groups', 'channels'):
            previous = {'name':'Сохранённый', 'url':'https://t.me/saved_source'}
            search = {'id':7, 'tg_id':1, 'kind':kind, 'project':'тема',
                      'project_kind':'topic', 'filters':{}, 'items':[previous]}
            async def collect(user, search, items):
                self.assertEqual(items, {'saved_source':previous})
                items['new_source'] = {'name':'Новый', 'url':'https://t.me/new_source'}
            with patch.object(parser, '_find_sources', side_effect=collect), patch.object(store, 'finish_search') as finish:
                await parser._run_search(search)
            self.assertIsNotNone(finish.call_args.args[1])
            self.assertEqual(len(finish.call_args.args[1]), 2)

    async def test_search_batch_gets_60_minutes_split_by_type(self):
        for parts, seconds in ((1, 3600), (2, 1800), (3, 1200)):
            with self.subTest(parts=parts), patch.object(parser, 'MAX_MINUTES', 15), \
                    patch.object(parser, '_find_sources') as find, \
                    patch.object(store, 'finish_search') as finish, \
                    patch.object(parser.asyncio, 'timeout', wraps=asyncio.timeout) as timeout:
                await parser._run_search({'id': 1, 'tg_id': 1, 'kind': 'groups', 'project': 'тема',
                                          'project_kind': 'topic', 'filters': {'budget_parts': parts}})
                timeout.assert_called_once_with(seconds)
                find.assert_awaited_once()
                finish.assert_called_once_with(1, [])

    async def test_search_finishes_and_feed_keeps_results_after_session_close(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(store, 'DB_PATH', Path(temp) / 'batch.db'):
            store.init_store()
            store.upsert_user(1, username='test', first_name='Test', last_name=None)
            store.set_channel_building(1, 'тема', 'topic')
            store.set_channel_ready(1, 'Описание')
            store.session_open(1)
            batch = store.create_search_batch(1, [('groups', {})])
            assert batch is not None
            started, resume = asyncio.Event(), asyncio.Event()

            async def find(user, search, items):
                started.set()
                await resume.wait()
                items['testgroup'] = {'name': 'Тестовый чат', 'url': 'https://t.me/testgroup'}

            with patch.object(parser, '_find_sources', side_effect=find):
                search = store.claim_search()
                assert search is not None
                job = asyncio.create_task(parser._run_cancelable_search(search))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    store.session_close(1)
                    rows = store.get_search_batch(1, batch)
                    assert rows is not None
                    self.assertEqual(rows[0]['status'], 'running')
                    resume.set()
                    await asyncio.wait_for(job, 2)
                finally:
                    if not job.done():
                        job.cancel()
                        await asyncio.gather(job, return_exceptions=True)
            rows = store.get_search_batch(1, batch)
            assert rows is not None
            self.assertEqual(rows[0]['status'], 'done')
            self.assertEqual(store.search_feed(1)['groups'][0]['name'], 'Тестовый чат')
