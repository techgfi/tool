import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from level3 import level3
from level4.pipeline import EnrichmentBatch
from scraper_utils import PageGone, navigate_pending

URL = "https://example.org/jobs/123"


def mock_page(*statuses, heading=""):
    page = MagicMock(url=URL)
    page.goto = AsyncMock(side_effect=[MagicMock(status=s, url=URL) for s in statuses])
    page.locator.return_value.all_inner_texts = AsyncMock(return_value=[heading])
    return page


class ClosedPageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sleep = patch("scraper_utils.asyncio.sleep", new_callable=AsyncMock)
        sleep.start()
        self.addCleanup(sleep.stop)

    async def test_ats_terminal_only_after_confirmed_missing(self):
        page = mock_page(404, 404, 404)
        self.assertEqual(await level3.scrape_page(page, URL), ("Gone", None))
        self.assertEqual(page.goto.await_count, 3)
        page.remove_listener.assert_called_once()
        for status in (403, 429, 503):
            page = mock_page(404, status)
            self.assertEqual(await level3.scrape_page(page, URL), ("Error", None))
            self.assertEqual(page.goto.await_count, 2)

    async def test_recovery_and_blank_page_are_not_closures(self):
        page = mock_page(404, 200)
        response = await navigate_pending(page, URL, timeout=1000, job_detail=True)
        self.assertEqual(response.status, 200)
        page = mock_page(200, heading="Applications are open")
        await navigate_pending(page, URL, timeout=1000, job_detail=True)
        self.assertEqual(page.goto.await_count, 1)

    async def test_explicit_expiry_applies_to_job_details_only(self):
        page = mock_page(200, 200, 200, heading="This job is no longer available.")
        with self.assertRaises(PageGone):
            await navigate_pending(page, URL, timeout=1000, job_detail=True)
        page = mock_page(200, heading="This job is no longer available.")
        await navigate_pending(page, URL, timeout=1000)
        page.locator.assert_not_called()

    async def test_confirmed_gone_only_retires_pending_row(self):
        db = MagicMock()
        update = db.table.return_value.update
        query = update.return_value.eq.return_value.eq.return_value.is_.return_value
        query.execute.return_value.data = [{"id": 42}]
        batch = EnrichmentBatch(db, 1)
        page = mock_page(410, 410, 410)

        async def worker(job):
            await navigate_pending(page, job["job_url"], timeout=1000, job_detail=True)

        await batch.run_workers([{"id": 42, "job_url": URL}], worker)
        batch.finish()
        self.assertFalse(update.call_args.args[0]["is_active"])
        update.return_value.eq.assert_called_once_with("id", 42)
        update.return_value.eq.return_value.eq.assert_called_once_with("job_url", URL)
        update.return_value.eq.return_value.eq.return_value.is_.assert_called_once_with(
            "original_description", "null"
        )
        query.execute.assert_called_once()

    async def test_failed_retirement_does_not_hide_write_failure(self):
        db = MagicMock()
        db.table.return_value.update.return_value.eq.return_value.eq.return_value.is_.return_value.execute.return_value.data = []
        batch = EnrichmentBatch(db, 1)
        await batch.run_workers(
            [{"id": 42, "job_url": URL}], AsyncMock(side_effect=PageGone())
        )
        with self.assertRaisesRegex(RuntimeError, "updates failed"):
            batch.finish()
