from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from tests.goal_browser_fixture import miniapp


class DemoOnlineTest(unittest.TestCase):
    msk = timezone(timedelta(hours=3))

    def timestamp(self, hour, minute=0):
        return datetime(2026, 12, 3, hour, minute, tzinfo=self.msk).timestamp()

    def test_daily_bounds_and_continuity(self):
        start = self.timestamp(0)
        values = [miniapp._demo_online(start + i * 60) for i in range(1441)]
        self.assertEqual(min(values), 100)
        self.assertEqual(max(values), 200)
        self.assertLessEqual(max(abs(a-b) for a,b in zip(values, values[1:])), 1)
        self.assertEqual(values[0], values[-1])
        self.assertLess(miniapp._demo_online(self.timestamp(4)), miniapp._demo_online(self.timestamp(15)))

    def test_me_reports_the_same_simulation_without_replacing_real_count(self):
        now = self.timestamp(15)
        with patch.object(miniapp.time, 'time', return_value=now), \
                patch.object(miniapp, '_seen', {90:now-5}), \
                patch.object(miniapp, 'search_flow', return_value=True), \
                patch.object(miniapp, '_is_operator', return_value=False), \
                patch.object(miniapp, 'messenger_enabled', return_value=False), \
                patch.object(miniapp, '_leads_view', return_value={}), \
                patch.object(miniapp, 'store'):
            def counts(uid):
                return miniapp.me({'tg_id':uid,'first_name':None,'username':None,'balance':0,'gift_claimed':0})['search_flow']
            first, second = counts(1), counts(2)
        self.assertEqual(first['demo_online'], second['demo_online'])
        self.assertEqual(first['demo_online'], 200)
        self.assertEqual(first['online'], 1)
