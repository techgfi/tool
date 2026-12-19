import asyncio
import unittest
from unittest.mock import patch

from scraper_utils import SustainabilityBatch


class SustainabilityBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_full_chunk_and_healthy_tail_are_both_counted(self):
        batch = SustainabilityBatch(object(), 2, ignore_duplicates=True)
        with patch(
            "scraper_utils.upsert_jobs_batched", side_effect=[TimeoutError(), (1, 0)]
        ) as write:
            for n in range(3):
                await batch.add({"job_url": str(n)})
            self.assertEqual(await batch.finish(), (1, 2))
        self.assertTrue(write.call_args.kwargs["ignore_duplicates"])
        self.assertEqual([len(c.args[2]) for c in write.call_args_list], [2, 1])

    async def test_concurrent_workers_do_not_resubmit_rows(self):
        batch = SustainabilityBatch(object(), 2)
        with patch("scraper_utils.upsert_jobs_batched", return_value=(1, 1)) as write:
            await asyncio.gather(*(batch.add({"job_url": str(n)}) for n in range(10)))
            self.assertEqual(await batch.finish(), (5, 5))
        urls = [row["job_url"] for c in write.call_args_list for row in c.args[2]]
        self.assertCountEqual(urls, map(str, range(10)))
