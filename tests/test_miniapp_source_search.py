import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

from api.miniapp_sources import collect, fresh_enough, topic_match


class SourceTests(unittest.IsolatedAsyncioTestCase):
    def test_topic_is_best_phrase_not_average(self):
        self.assertEqual(topic_match(['вакансии iOS', 'работа Android разработчик'], 'Android разработчики'),
                         (2/3, 'работа Android разработчик'))

    async def test_group_partial_match_and_exclusion_are_distinct(self):
        now = datetime.now(timezone.utc)
        good = N(id=1, username='ios_jobs', title='Вакансии iOS', megagroup=True, participants_count=120)
        bad = N(id=2, username='ios_courses', title='Вакансии iOS курсы', megagroup=True, participants_count=2500)
        client = AsyncMock(return_value=N(chats=[good, bad], full_chat=N(about='', participants_count=None)))
        client.get_messages.return_value = [N(date=now, action=None, message='Новый пост')]
        items = {}
        search = {'kind':'groups','project':'iOS','filters':{'keywords':'вакансии iOS разработчик', 'exclude_keywords':'курсы', 'match_min':60}}
        info = await collect(client, search, items, AsyncMock())
        self.assertEqual(list(items), ['ios_jobs'])
        self.assertEqual(items['ios_jobs']['topic_score'], 2/3)
        self.assertEqual(info['misses']['excluded'], 1)
        items.clear()
        search['filters']['match_min'] = 100
        info = await collect(client, search, items, AsyncMock())
        self.assertEqual(items, {})
        self.assertEqual(info['misses']['topic'], 1)

    async def test_groups_never_use_youtube_and_enforce_city_and_activity(self):
        now = datetime.now(timezone.utc)
        entities = [N(id=1, username='mos_beauty', title='Маникюр Москва', megagroup=True, participants_count=25),
                    N(id=2, username='spb_beauty', title='Маникюр Петербург', megagroup=True, participants_count=200),
                    N(id=3, username='old_beauty', title='Маникюр Москва', megagroup=True, participants_count=100)]
        client = AsyncMock()
        client.side_effect = [N(chats=entities), N(full_chat=N(about="",participants_count=25)),
                              N(full_chat=N(about="",participants_count=200))]
        client.get_messages.side_effect = lambda ent, **_: [N(date=now-timedelta(days=30 if ent.id==3 else 1), action=None, message='Есть вопрос')]
        yt = AsyncMock(side_effect=AssertionError('YouTube запрещён для чатов'))
        items = {}
        await collect(client, {'kind':'groups','project':'маникюр','filters':{'keywords':'маникюр','city':'Москва','source_days':7}}, items, yt)
        self.assertEqual(list(items), ['mos_beauty'])
        yt.assert_not_awaited()

    async def test_channels_merge_sources_and_apply_comments_and_minimum(self):
        now = datetime.now(timezone.utc)
        ent = N(id=10, username='design_one', title='Дизайн', broadcast=True, participants_count=100)
        other = N(id=11, username='design_two', title='Дизайн', broadcast=True, participants_count=100)
        client = AsyncMock()
        client.side_effect = [N(chats=[ent]), N(full_chat=N(about='',participants_count=100)), N(full_chat=N(about='',participants_count=100))]
        client.get_entity.return_value = other
        client.get_messages.side_effect = lambda ch, **_: [N(date=now,action=None,message='Дизайн',replies=N(comments=ch.id==11))]
        yt = AsyncMock(return_value=['design_one','design_two'])
        items={}
        await collect(client, {'kind':'channels','project':'дизайн','filters':{'min_members':50,'source_days':7,'comments_only':True}}, items,yt)
        self.assertEqual(list(items),['design_two'])
        yt.assert_awaited_once()

    async def test_gets_description_for_admitted_group_without_using_it_as_a_filter(self):
        from telethon.tl.functions.channels import GetFullChannelRequest
        ent = N(id=10, username='design_one', title='Дизайн', megagroup=True, participants_count=100)
        client = AsyncMock(side_effect=[N(chats=[ent]), N(full_chat=N(about='Правила; и описание', participants_count=100))])
        client.get_messages.return_value = []
        items = {}
        await collect(client, {'kind':'groups','project':'дизайн','filters':{}}, items, AsyncMock())
        self.assertEqual(items['design_one'].get('description'), 'Правила; и описание')
        self.assertIsInstance(client.await_args.args[0], GetFullChannelRequest)

    async def test_old_channel_cards_do_not_cap_a_new_window_round(self):
        previous = {f'channel_{i}': {'url': f'https://t.me/channel_{i}'} for i in range(30)}
        known = N(id=10, username='channel_0', title='Дизайн', broadcast=True, participants_count=100)
        fresh = N(id=11, username='design_fresh', title='Дизайн', broadcast=True, participants_count=100)
        client = AsyncMock(side_effect=[N(chats=[known, fresh]), N(full_chat=N(about='Дизайн и работа', participants_count=100))])
        client.get_messages.return_value = []
        await collect(client, {'kind':'channels','project':'дизайн','filters':{},'deadline_at':12345,'round_index':2},
                      previous, AsyncMock(return_value=[]))
        self.assertIn('design_fresh', previous)
        self.assertEqual(len(previous), 31)
        self.assertEqual(client.get_messages.await_args.args[0], fresh)

    def test_freshness_is_strict(self):
        now=datetime.now(timezone.utc)
        self.assertTrue(fresh_enough(now-timedelta(hours=24),24,now))
        self.assertFalse(fresh_enough(now-timedelta(hours=24,seconds=1),24,now))
        self.assertFalse(fresh_enough(None,24,now))
