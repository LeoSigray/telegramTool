import unittest


class StrategyTests(unittest.TestCase):
    def test_cold_start_does_not_invent_quality(self):
        from api import search_strategy as strategy
        choice = strategy.choose([])
        self.assertEqual(choice['name'], 'focused')
        self.assertEqual(choice['reason'], 'collecting_evidence')
        self.assertIsNone(choice['quality_lower'])

    @staticmethod
    def sample(name, seconds, good=True, count=10):
        return [{'strategy': name, 'batch_seconds': seconds, 'ratings':
                 [(f'{name}-{i}-{j}', good) for j in range(3)]} for i in range(count)]

    def test_faster_qualified_strategy_wins(self):
        from api import search_strategy as strategy
        rows = self.sample('focused', 220) + self.sample('expanded', 90)
        picked = strategy.choose(rows)
        self.assertEqual(picked['name'], 'expanded')
        self.assertEqual(picked['reason'], 'within_bounds')

    def test_fast_bad_strategy_cannot_trade_away_quality(self):
        from api import search_strategy as strategy
        picked = strategy.choose(self.sample('focused', 220) + self.sample('expanded', 20, False))
        self.assertEqual(picked['name'], 'focused')
        self.assertEqual(picked['reason'], 'quality_before_speed')

    def test_no_votes_and_repeated_people_are_not_confident_quality(self):
        from api import search_strategy as strategy
        rows = [{'strategy':'expanded', 'batch_seconds':1, 'ratings':[('same',True)]*3} for _ in range(30)]
        self.assertEqual(strategy.choose(rows)['reason'], 'collecting_evidence')

    def test_empty_runs_count_against_speed(self):
        from api import search_strategy as strategy
        slow = self.sample('focused', 200)
        empty = self.sample('expanded', 1) + [{'strategy':'expanded', 'batch_seconds':None, 'ratings':[]}]*15
        self.assertEqual(strategy.choose(slow+empty)['name'], 'focused')

    def test_unknown_alternative_still_gets_bounded_evidence(self):
        from api import search_strategy as strategy
        rows = self.sample('focused', 90, count=14)
        picked = strategy.choose(rows)
        self.assertEqual(picked['name'], 'expanded')
        self.assertEqual(picked['reason'], 'collecting_evidence')

    def test_two_known_bad_strategies_do_not_trigger_relaxation(self):
        from api import search_strategy as strategy
        choice = strategy.choose(self.sample('focused', 1, False)+self.sample('expanded', 2, False))
        self.assertTrue(choice['blocked'])

    def test_bounded_history_does_not_stop_exploration(self):
        from api import search_strategy as strategy
        rows = self.sample('focused', 90, count=100)
        rows[0]['attempt'] = 104
        self.assertEqual(strategy.choose(rows)['name'], 'expanded')
        self.assertEqual(strategy.choose(rows)['attempt'], 105)

    def test_exploration_is_bounded_and_requires_completed_history(self):
        from api import search_strategy as strategy
        rows = [{'strategy':'focused', 'batch_seconds':None, 'ratings':[]}] * 4
        self.assertEqual(strategy.choose(rows)['name'], 'expanded')
        self.assertEqual(strategy.choose(rows + rows)['name'], 'focused')
