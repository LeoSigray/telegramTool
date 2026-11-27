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
            self.assertEqual(result['people'], [{'search_id': 2, 'id': 0, 'name': 'New'}])
            self.assertEqual(result['groups'], [])
            self.assertEqual(result['channels'], [])


if __name__ == '__main__':
    unittest.main()
