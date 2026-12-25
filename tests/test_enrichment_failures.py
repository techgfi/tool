import asyncio
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from datetime import datetime, timezone

from level4.pipeline import (
    EnrichmentBatch,
    check_discovery,
    filter_boards_to_poll,
    insert_new_jobs,
    resolve_published_date,
)


class RejectedWrite(Exception):
    code = "23503"


class EnrichmentTests(unittest.IsolatedAsyncioTestCase):
    def test_failed_boards_are_not_empty_boards(self):
        with patch.dict(
            sys.modules,
            {"playwright.async_api": MagicMock(), "playwright.sync_api": MagicMock()},
        ):
            from level4 import keka_git
        page = MagicMock()
        page.goto.return_value.status = 503
        jobs, status = keka_git.scrape_keka_jobs(page, "https://acme.keka.com", "1")
        self.assertEqual((jobs, status), ([], "failed"))
        page.wait_for_selector.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "job board visits failed"):
            check_discovery([{"status": status}])
        check_discovery([{"status": status}, {"status": "empty"}])
        check_discovery([])

    async def test_write_failure_does_not_abort_remaining_jobs(self):
        db = MagicMock()
        execute = db.table.return_value.update.return_value.eq.return_value.execute
        execute.side_effect = [RejectedWrite(), MagicMock(data=[{"id": 2}])]
        batch = EnrichmentBatch(db, 2)
        await batch.save(1, {"original_description": "first"})
        await batch.save(
            2, {"original_description": "second", "location": "", "min_exp": 0}
        )
        self.assertEqual(batch.updated, 1)
        payload = db.table.return_value.update.call_args.args[0]
        self.assertEqual(payload["min_exp"], 0)
        self.assertNotIn("location", payload)
        with self.assertRaisesRegex(RuntimeError, "1 job updates failed"):
            batch.finish()

    async def test_smart_api_detects_zero_row_write(self):
        with patch.dict(
            sys.modules,
            {"playwright.async_api": MagicMock(), "playwright.sync_api": MagicMock()},
        ):
            from level4 import smart_git
        db = MagicMock()
        db.table.return_value.update.return_value.eq.return_value.execute.return_value.data = []
        jobs = [{"id": 1, "job_url": "https://jobs.smartrecruiters.com/acme/123"}]
        with (
            patch.object(smart_git, "fetch_pending_jobs", return_value=jobs),
            patch.object(
                smart_git,
                "fetch_posting_detail_api",
                return_value={"original_description": "role"},
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "1 job updates failed"):
                await smart_git.run_enrichment(db)

    async def test_keka_all_timeouts_fail_after_browser_cleanup(self):
        with patch.dict(
            sys.modules,
            {"playwright.async_api": MagicMock(), "playwright.sync_api": MagicMock()},
        ):
            from level4 import keka_git
        browser = AsyncMock()
        page = browser.new_context.return_value.new_page.return_value
        page.goto.side_effect = TimeoutError()
        jobs = [{"id": 1, "job_url": "https://acme.keka.com/jobdetails/1"}]
        with (
            patch.object(keka_git, "fetch_pending_jobs", return_value=jobs),
            patch.object(keka_git, "async_playwright") as playwright,
        ):
            playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(
                return_value=browser
            )
            with self.assertRaisesRegex(RuntimeError, "No descriptions saved"):
                await keka_git.run_stage_2_enrichment(MagicMock())
        page.close.assert_awaited_once()
        browser.close.assert_awaited_once()

    async def test_isolated_extraction_failure_allows_healthy_jobs_to_finish(self):
        db = MagicMock()
        db.table.return_value.update.return_value.eq.return_value.execute.return_value.data = [
            {"id": 2}
        ]
        batch = EnrichmentBatch(db, 2)

        async def worker(job):
            if job["id"] == 1:
                raise TimeoutError()
            await asyncio.sleep(0)
            await batch.save(job["id"], {"original_description": "role"})

        await batch.run_workers([{"id": 1}, {"id": 2}], worker)
        batch.finish()
        self.assertEqual(batch.updated, 1)

    def test_ambiguous_insert_is_not_replayed(self):
        db = MagicMock()
        table = db.table.return_value
        table.select.return_value.in_.return_value.execute.return_value.data = [
            {"job_url": "old"}
        ]
        table.insert.return_value.execute.side_effect = TimeoutError("lost response")
        with self.assertRaises(TimeoutError):
            insert_new_jobs(db, [{"job_url": u} for u in ("old", "new", "new")])
        table.insert.assert_called_once_with([{"job_url": "new"}])

    def test_only_confirmed_rejections_split_batch(self):
        db = MagicMock()
        table = db.table.return_value
        table.select.return_value.in_.return_value.execute.return_value.data = []
        table.insert.return_value.execute.side_effect = [
            RejectedWrite(),
            RejectedWrite(),
            MagicMock(),
        ]
        self.assertEqual(
            insert_new_jobs(db, [{"job_url": "first"}, {"job_url": "second"}]), 1
        )
        self.assertEqual(table.insert.call_count, 3)

    def test_unique_violation_only_skipped_when_url_now_exists(self):
        class Conflict(Exception):
            code = "23505"

        for committed in (True, False):
            table = MagicMock()
            db = MagicMock()
            db.table.return_value = table
            row = {"job_url": "https://example.org/job"}
            table.select.return_value.in_.return_value.execute.side_effect = [
                MagicMock(data=[]),
                MagicMock(data=[row] if committed else []),
            ]
            table.insert.return_value.execute.side_effect = Conflict()
            self.assertEqual(insert_new_jobs(db, [row]), 0 if committed else 1)
            table.insert.assert_called_once()

    def test_poll_frequency_skips_paused_and_off_window_weekly_boards(self):
        rows = [
            {"id": "d", "poll_frequency": "daily"},
            {"id": "w", "poll_frequency": "weekly"},
            {"id": "p", "poll_frequency": "paused"},
            {"id": "t", "poll_frequency": "paussed"},
            {"id": "x"},
        ]
        mon_morning = datetime(2026, 12, 28, 6, 30, tzinfo=timezone.utc)
        mon_afternoon = datetime(2026, 12, 28, 10, 30, tzinfo=timezone.utc)
        tue_morning = datetime(2026, 12, 29, 6, 30, tzinfo=timezone.utc)
        with patch("builtins.print") as log:
            self.assertEqual([r["id"] for r in filter_boards_to_poll(rows, mon_morning)], ["d", "w", "t", "x"])
            self.assertEqual([r["id"] for r in filter_boards_to_poll(rows, mon_afternoon)], ["d", "w", "t", "x"])
            self.assertEqual([r["id"] for r in filter_boards_to_poll(rows, tue_morning)], ["d", "t", "x"])
        output = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertIn("Unknown poll_frequency 'paussed'", output)
        self.assertIn("1 paused and 1 off-schedule weekly", output)

    def test_resolve_published_date_precedence_and_validation(self):
        self.assertEqual(resolve_published_date("2026-12-20", "2026-12-01", "2026-12-25T06:00:00Z"), "2026-12-20")
        self.assertEqual(resolve_published_date("   ", "2026-12-01", "2026-12-25T06:00:00Z"), "2026-12-01")
        self.assertEqual(resolve_published_date("not-a-date", "   ", "2026-12-25T23:30:00-05:00"), "2026-12-26")
        self.assertIsNone(resolve_published_date("2026-02-30", "2026-99-99", "abcd-ef-ghT00:00:00Z"))

    async def test_run_workers_sanitizes_urls_and_blank_error_messages(self):
        batch = EnrichmentBatch(MagicMock(), 2)

        async def worker(job):
            if job["id"] == 1:
                raise RuntimeError("Navigation failed at https://example.zohorecruit.com/job?digest=SECRET#frag")
            raise RuntimeError("   \n  ")

        with patch("builtins.print") as log:
            await batch.run_workers([{"id": 1}, {"id": 2}], worker)
        messages = [str(call.args[0]) for call in log.call_args_list]
        self.assertIn("https://example.zohorecruit.com/job", messages[0])
        self.assertNotIn("SECRET", messages[0])
        self.assertNotIn("digest", messages[0])
        self.assertTrue(messages[1].endswith("(RuntimeError)"))
