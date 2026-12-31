import unittest

from daily_publications import inserted


class DailyPublicationTests(unittest.TestCase):
    def test_failed_run_with_final_summary_still_counts_confirmed_inserts(self):
        log = 'timestamp {"event": "job_quality", "source": "jobs", "counts": {"inserted": 3}}'
        self.assertEqual(inserted(log, "jobs", False), 3)
        self.assertIsNone(inserted(log, "jobs_sustain", False))

    def test_legacy_counters_are_cumulative_and_partial_logs_are_unknown(self):
        log = "jobs through ID 70: {'inserted': 2}\njobs through ID 20: {'inserted': 5}"
        self.assertEqual(inserted(log, "jobs", True), 5)
        self.assertIsNone(inserted(log, "jobs", False))
        self.assertIsNone(inserted("", "jobs", True))

    def test_verified_counts_never_fall_back_to_raw_inserts(self):
        log = 'timestamp {"event": "job_quality", "source": "jobs", "counts": {"inserted": 12, "confirmed_listed": 7}}'
        self.assertEqual(inserted(log, "jobs", True, "confirmed_listed"), 7)
        self.assertIsNone(inserted("jobs through ID 2: {'inserted': 20}", "jobs", True, "confirmed_listed"))
