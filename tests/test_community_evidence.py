import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from api.miniapp_parse import _lead_evidence
from data.miniapp_store import _card_evidence
from parsing.smart import interest
from parsing.smart.features import Features
from parsing.smart.models import Message, Source
from parsing.smart.scoring import Cand
from parsing.smart.settings import Params


class CommunityEvidenceTest(unittest.TestCase):
    def score(self, sources, active, member):
        now = datetime.now(timezone.utc)
        c = Cand(Message(1, 5, now, 7, 'user', 'Ищу помощь'), sources[1], None, Features())
        lex = NS(decision_maker=NS(find=lambda _: []))
        interest.score_all([c], {7: interest.PersonStats(active=active, member=member)}, {},
                           sources, lex, Params(channel='test'), now)
        return c

    def test_public_list_survives_scoring_api_store_with_independent_flags(self):
        sources = {1: Source(1, 'Публичный чат', 'public_chat'),
                   2: Source(2, 'Второй чат', 'second_chat')}
        c = self.score(sources, {1}, {2})
        evidence = _card_evidence({'evidence': _lead_evidence(c)})
        self.assertEqual(evidence.get('communities'), [
            {'title': 'Публичный чат', 'url': 'https://t.me/public_chat', 'activity': True,
             'confirmed_membership': False, 'scope': 'source'},
            {'title': 'Второй чат', 'url': 'https://t.me/second_chat', 'activity': False,
             'confirmed_membership': True, 'scope': 'source'}])
        self.assertEqual(evidence['target_communities'], 2)
        self.assertEqual(evidence['communities_unavailable'], 0)
        self.assertEqual(evidence['quote'], 'Ищу помощь')
        self.assertEqual(evidence['url'], 'https://t.me/public_chat/5')

    def test_linked_discussion_dedup_and_private_sources_are_not_disclosed(self):
        sources = {1: Source(1, 'Канал', 'public_channel', 'channel', linked_chat_id=2),
                   2: Source(2, 'Обсуждение', 'public_discussion'),
                   3: Source(3, 'Секрет 998877'),
                   4: Source(4, 'Безопасный', 'other_channel', 'channel', linked_chat_id=5)}
        c = self.score(sources, {1, 2, 3}, {1, 2, 4})
        evidence = _card_evidence({'evidence': _lead_evidence(c)})
        self.assertEqual(evidence['target_communities'], 3)
        self.assertEqual(evidence['communities_unavailable'], 1)
        self.assertEqual(evidence['communities'], [
            {'title': 'Обсуждение', 'url': 'https://t.me/public_discussion', 'activity': True,
             'confirmed_membership': True, 'scope': 'source'},
            {'title': 'Безопасный', 'url': 'https://t.me/other_channel', 'activity': False,
             'confirmed_membership': True, 'scope': 'discussion'}])
        self.assertNotIn('998877', str(evidence))
        self.assertNotIn('t.me/c/', str(evidence))

    def test_legacy_count_only_is_not_given_an_invented_list(self):
        self.assertEqual(_card_evidence({'evidence': {'kind': 'activity', 'target_communities': 5}}),
                         {'kind': 'activity', 'target_communities': 5})


if __name__ == '__main__':
    unittest.main()
