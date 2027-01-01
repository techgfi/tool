import unittest
from unittest.mock import Mock

from enrichment_usage import Usage


class UsageRetryTests(unittest.TestCase):
    def _make_db(self, select_sequence, update_sequence):
        db = Mock()
        table = db.table.return_value
        table.select.return_value.eq.return_value.eq.return_value.execute.side_effect = [
            Mock(data=rows) for rows in select_sequence
        ]
        table.update.return_value.eq.return_value.eq.return_value.eq.return_value.execute.side_effect = [
            Mock(data=rows) for rows in update_sequence
        ]
        return db, table

    def test_retries_once_on_cas_conflict_and_succeeds(self):
        db, table = self._make_db(
            select_sequence=[[{"credits_used": 10}], [{"credits_used": 11}]],
            update_sequence=[[], [{"credits_used": 12}]],
        )
        usage = Usage(db)
        self.assertTrue(usage.reserve("tavily"))
        self.assertEqual(table.update.call_count, 2)
        self.assertEqual(usage.attempts["tavily"], 1)
        self.assertNotIn("tavily", usage.errors)
        self.assertEqual(next(iter(usage.balances.values())), 12)

    def test_cas_retry_stops_cleanly_when_limit_reached_without_poisoning(self):
        db, table = self._make_db(
            select_sequence=[[{"credits_used": 989}], [{"credits_used": 990}]],
            update_sequence=[[]],
        )
        usage = Usage(db)
        self.assertFalse(usage.reserve("tavily"))
        self.assertEqual(table.update.call_count, 1)
        self.assertNotIn("tavily", usage.errors)

    def test_two_consecutive_cas_conflicts_disable_provider(self):
        db, table = self._make_db(
            select_sequence=[[{"credits_used": 10}], [{"credits_used": 10}]],
            update_sequence=[[], []],
        )
        usage = Usage(db)
        self.assertFalse(usage.reserve("tavily"))
        self.assertFalse(usage.reserve("tavily"))
        self.assertEqual(table.update.call_count, 2)
        self.assertIn("tavily", usage.errors)

    def test_exception_disables_provider(self):
        db = Mock()
        db.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.side_effect = RuntimeError("boom")
        usage = Usage(db)
        self.assertFalse(usage.reserve("exa"))
        self.assertIn("exa", usage.errors)

    def test_rpc_reserves_and_separates_credits_from_calls(self):
        db = Mock()
        db.rpc.return_value.execute.return_value.data = 4
        usage = Usage(db)
        self.assertTrue(usage.reserve("enrow", cost=4))
        self.assertEqual(usage.attempts["enrow"], 1)
        self.assertEqual(usage.credits["enrow"], 4)
        self.assertNotIn("enrow", usage.errors)
        db.table.assert_not_called()

    def test_legacy_rpc_minus_one_falls_back_to_cas_when_under_limit(self):
        db, table = self._make_db(
            select_sequence=[[{"credits_used": 10}]],
            update_sequence=[[{"credits_used": 11}]],
        )
        db.rpc.return_value.execute.return_value.data = -1
        usage = Usage(db)
        self.assertTrue(usage.reserve("tavily"))
        self.assertFalse(usage._rpc_supported)
        self.assertEqual(table.update.call_count, 1)
        self.assertEqual(usage.credits["tavily"], 1)

    def test_insert_23505_retries_without_poisoning(self):
        db = Mock()
        table = db.table.return_value
        table.select.return_value.eq.return_value.eq.return_value.execute.side_effect = [
            Mock(data=[]), Mock(data=[{"credits_used": 1}]),
        ]
        table.insert.return_value.execute.side_effect = RuntimeError("23505 duplicate key value")
        table.update.return_value.eq.return_value.eq.return_value.eq.return_value.execute.return_value = Mock(data=[{"credits_used": 2}])
        usage = Usage(db)
        self.assertTrue(usage.reserve("tavily"))
        self.assertNotIn("tavily", usage.errors)
        self.assertEqual(usage.attempts["tavily"], 1)
        self.assertEqual(usage.credits["tavily"], 1)


if __name__ == "__main__":
    unittest.main()
