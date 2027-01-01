import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from level4.pipeline import EnrichmentBatch, filter_backoff_jobs, select_pending_jobs
from scraper_utils import fetch_sustain_companies, record_sustain_scrapes, retry_after_delay


class _MissingColError(Exception):
    code = "42703"


class _MissingCacheError(Exception):
    code = "PGRST204"


def _load_level4():
    fake_pw = MagicMock()
    with patch.dict(sys.modules, {"playwright.async_api": fake_pw, "playwright.sync_api": fake_pw}):
        from level4 import freshteam_git, keka_git, lever_git, smart_git, workable_git, zoho_git

        return keka_git, workable_git, lever_git, smart_git, freshteam_git, zoho_git


def _load_sustain():
    fake_pw = MagicMock()
    with patch.dict(sys.modules, {"playwright.async_api": fake_pw, "playwright.sync_api": fake_pw}):
        from Sustainability import Eightfold_full, darwinbox, keka, oracle_common, smart, workable, workday, zohojobs

        return darwinbox, workday, oracle_common, smart, Eightfold_full, zohojobs, keka, workable


class ScraperHygieneTests(unittest.IsolatedAsyncioTestCase):
    def test_record_sustain_scrapes_emits_structured_json_for_unmapped_and_sanitizes_urls(self):
        ats_rows = [{"id": "uuid-1", "ats_url": "https://jll.wd1.myworkdayjobs.com/jllcareers"}]
        db = MagicMock()
        obs = [
            {
                "url": "https://jll.wd1.myworkdayjobs.com/jllcareers?digest=SECRET",
                "company": "JLL",
                "company_sustain_id": 10,
                "status": "success",
            },
            {
                "url": "https://brigade.darwinbox.in/allJobs?token=SECRET2#frag",
                "company": "Brigade",
                "company_sustain_id": 11,
                "status": "failed",
                "reason": "http_403",
            },
        ]
        buf = io.StringIO()
        with patch("scraper_utils.fetch_all_rows", return_value=ats_rows), redirect_stdout(buf):
            written, unmapped = record_sustain_scrapes(db, obs, label="Test")
        self.assertEqual((written, unmapped), (1, 1))
        out = buf.getvalue()
        self.assertIn("logged=1, unmapped=1 (failed=1)", out)
        self.assertNotIn("SECRET", out)
        json_line = next(line for line in out.splitlines() if "SCRAPE_TELEMETRY_JSON=" in line)
        payload = json.loads(json_line.split("SCRAPE_TELEMETRY_JSON=", 1)[1])
        self.assertEqual(payload["logged"], 1)
        self.assertEqual(payload["unmapped"], 1)
        self.assertEqual(
            [(b["company"], b["mapping"], b["status"], b.get("reason")) for b in payload["boards"]],
            [("JLL", "mapped", "success", None), ("Brigade", "unmapped", "failed", "http_403")],
        )
        self.assertEqual(payload["boards"][1]["url"], "https://brigade.darwinbox.in/allJobs")

    def test_fetch_sustain_companies_falls_back_when_poll_frequency_missing(self):
        rows = [{"id": 1, "company_name": "Acme", "jobs_page_url": "https://example.com", "ats_detected": "workday"}]
        calls = []

        def fake_fetch(factory):
            calls.append(factory)
            if len(calls) == 1:
                raise _MissingColError("column companies_sustain.poll_frequency does not exist")
            return rows

        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(fetch_sustain_companies(MagicMock(), fetch_fn=fake_fetch), rows)
        self.assertEqual(len(calls), 2)
        self.assertIn("poll_frequency column absent", buf.getvalue())

        calls.clear()

        def fake_pgrst(factory):
            calls.append(factory)
            if len(calls) == 1:
                raise _MissingCacheError("Could not find the 'poll_frequency' column of 'companies_sustain'")
            return rows

        with redirect_stdout(io.StringIO()):
            self.assertEqual(fetch_sustain_companies(MagicMock(), fetch_fn=fake_pgrst), rows)

        def fake_other(_factory):
            raise RuntimeError("network down")

        with self.assertRaisesRegex(RuntimeError, "network down"):
            fetch_sustain_companies(MagicMock(), fetch_fn=fake_other)

    def test_sustain_runners_honor_poll_frequency_paused(self):
        darwinbox, workday, oracle_common, smart, eightfold, zohojobs, keka, workable = _load_sustain()
        for mod, ats in [
            (darwinbox, "darwinbox"),
            (workday, "workday"),
            (smart, "smartrecruiters"),
            (eightfold, "eightfold"),
            (zohojobs, "zoho"),
            (keka, "keka"),
            (workable, "workable"),
        ]:
            row = {
                "id": 1,
                "company_name": "PausedCo",
                "jobs_page_url": "https://paused.example/jobs",
                "ats_detected": ats,
                "poll_frequency": "paused",
            }
            buf = io.StringIO()
            with (
                patch.object(mod, "create_supabase_from_env"),
                patch.object(mod, "fetch_all_rows", return_value=[row]),
                patch.object(mod, "load_existing_urls") as load_existing,
                redirect_stdout(buf),
            ):
                mod.run()
            load_existing.assert_not_called()
            self.assertIn("Skipping 1 paused", buf.getvalue())

        ora_row = {
            "id": 1,
            "company_name": "PausedOra",
            "jobs_page_url": "https://ora.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
            "ats_detected": "oracle cloud",
            "poll_frequency": "paused",
        }
        buf = io.StringIO()
        with (
            patch.object(oracle_common, "create_supabase_from_env"),
            patch.object(oracle_common, "fetch_all_rows", return_value=[ora_row]),
            patch.object(oracle_common, "load_existing_urls") as load_existing,
            redirect_stdout(buf),
        ):
            oracle_common.run_oracle(lambda _: True, "Oracle Cloud")
        load_existing.assert_not_called()
        self.assertIn("Skipping 1 paused", buf.getvalue())

    def test_sustain_darwinbox_exits_nonzero_on_100pct_http_403(self):
        darwinbox, *_ = _load_sustain()
        boards = [
            {"id": 1, "company_name": "A", "jobs_page_url": "https://a.darwinbox.in/allJobs", "ats_detected": "darwinbox"},
            {"id": 2, "company_name": "B", "jobs_page_url": "https://b.darwinbox.in/allJobs", "ats_detected": "darwinbox"},
        ]
        page = MagicMock(url="https://a.darwinbox.in/allJobs")
        page.goto.return_value = MagicMock(status=403)
        browser = MagicMock()
        browser.new_context.return_value.new_page.return_value = page
        with (
            patch.object(darwinbox, "create_supabase_from_env"),
            patch.object(darwinbox, "fetch_all_rows", return_value=boards),
            patch.object(darwinbox, "load_existing_urls", return_value=set()),
            patch.object(darwinbox, "sync_playwright") as pw,
            patch.object(darwinbox, "record_sustain_scrapes"),
            patch.object(darwinbox.time, "sleep"),
            redirect_stdout(io.StringIO()),
        ):
            pw.return_value.__enter__.return_value.chromium.launch.return_value = browser
            with self.assertRaisesRegex(RuntimeError, "All 2 Darwinbox boards failed or blocked access"):
                darwinbox.run()

    def test_sustain_smart_exits_nonzero_when_all_api_boards_fail_with_zero_saved(self):
        _, workday, oracle_common, smart, *_ = _load_sustain()
        self.assertEqual(workday.MAX_PAGES, 60)
        self.assertEqual(oracle_common.MAX_PAGES, 80)
        self.assertEqual(smart.MAX_API_PAGES, 80)

        rows = [{"id": 1, "company_name": "SR", "jobs_page_url": "https://jobs.smartrecruiters.com/SR", "ats_detected": "SmartRecruiters"}]
        page0 = {"totalFound": 150, "content": [{"id": "1", "name": "ESG Lead", "location": {"country": "in"}}]}
        with (
            patch.object(smart, "create_supabase_from_env"),
            patch.object(smart, "fetch_all_rows", return_value=rows),
            patch.object(smart, "load_existing_urls", return_value=set()),
            patch.object(smart, "_get_json", side_effect=[page0, None]),
            patch.object(smart, "_fetch_detail_api", return_value=None),
            patch.object(smart, "_scrape_pw_fallback", return_value=(0, 0, 0)),
            patch.object(smart, "record_sustain_scrapes"),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(RuntimeError, "No SmartRecruiters descriptions recovered|All 1 SmartRecruiters boards failed"):
                smart.run()

    def test_retry_after_delay_and_workday_429_skips_playwright_fallback(self):
        resp_429 = MagicMock(headers={"Retry-After": "12"})
        with patch("scraper_utils.random.uniform", return_value=0.25):
            self.assertEqual(retry_after_delay(resp_429, 0, base=2.0, cap=30.0), 12.25)
            resp_bad = MagicMock(headers={"Retry-After": "Wed, 01 Jan 2027 00:00:00 GMT"})
            self.assertEqual(retry_after_delay(resp_bad, 1, base=2.0, cap=30.0), 4.25)
            self.assertEqual(retry_after_delay(resp_429, 5, base=2.0, cap=10.0), 10.0)

        _, workday, *_ = _load_sustain()
        session = MagicMock()
        session.post.return_value = MagicMock(status_code=429, headers={"Retry-After": "5"})
        target = {"id": 1, "company": "WD429", "url": "https://wd.wd1.myworkdayjobs.com/Careers", "company_sustain_id": 1}
        with (
            patch.object(workday, "_cxs_session", return_value=session),
            patch.object(workday.time, "sleep") as sleep,
            redirect_stdout(io.StringIO()),
        ):
            status, jobs = workday._discover_via_cxs(target, set(), set(), set())
        self.assertEqual((status, jobs), ("rate_limited", []))
        self.assertEqual(session.post.call_count, workday.CXS_RETRIES)
        self.assertEqual(sleep.call_count, workday.CXS_RETRIES - 1)

        with (
            patch.object(workday, "create_supabase_from_env"),
            patch.object(workday, "fetch_all_rows", return_value=[{"id": 1, "company_name": "WD429", "jobs_page_url": target["url"], "ats_detected": "Workday"}]),
            patch.object(workday, "load_existing_urls", return_value=set()),
            patch.object(workday, "_discover_via_cxs", return_value=("rate_limited", [])),
            patch.object(workday, "sync_playwright") as pw,
            patch.object(workday, "record_sustain_scrapes") as telemetry,
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(RuntimeError, "All 1 Workday boards failed"):
                workday.run()
        pw.assert_not_called()
        self.assertEqual(telemetry.call_args.args[1][0]["reason"], "http_429")

    def test_level4_timeout_maps_to_failed_not_empty(self):
        keka_git, workable_git, lever_git, smart_git, freshteam_git, _ = _load_level4()
        page = MagicMock(url="https://example.com/careers")
        page.goto.return_value = MagicMock(status=200)
        page.wait_for_selector.side_effect = TimeoutError("timeout")
        page.title.return_value = "Careers"
        page.locator.return_value.all_inner_texts.return_value = []
        page.locator.return_value.count.return_value = 0
        page.locator.return_value.inner_text.return_value = ""

        for fn in (
            keka_git.scrape_keka_jobs,
            workable_git.scrape_site,
            lever_git._scrape_site_playwright,
            smart_git._scrape_site_playwright,
            freshteam_git.scrape_site,
        ):
            with redirect_stdout(io.StringIO()):
                jobs, status = fn(page, "https://example.com/careers", "sid")
            self.assertEqual((jobs, status), ([], "failed"), fn.__module__)

        # Explicit empty-board text stays "empty".
        page.locator.return_value.inner_text.return_value = "0 open jobs available"
        for fn in (
            keka_git.scrape_keka_jobs,
            workable_git.scrape_site,
            lever_git._scrape_site_playwright,
            smart_git._scrape_site_playwright,
            freshteam_git.scrape_site,
        ):
            jobs, status = fn(page, "https://example.com/careers", "sid")
            self.assertEqual((jobs, status), ([], "empty"), fn.__module__)

    async def test_level4_stage2_logs_classified_skip_reasons_and_warns_on_single_stuck_row(self):
        keka_git, workable_git, lever_git, smart_git, freshteam_git, zoho_git = _load_level4()

        # Zoho single stuck row logs reason + sanitized URL and warns without crashing CI.
        zoho_job = {"id": 99, "job_url": "https://acme.zohorecruit.in/jobs/Careers/1?digest=SECRET"}
        browser = AsyncMock()
        buf = io.StringIO()
        with (
            patch.object(zoho_git, "select_pending_jobs", return_value=[zoho_job]),
            patch.object(zoho_git, "_http_get_html", return_value=None),
            patch.object(zoho_git, "_fetch_html_pw", new_callable=AsyncMock, return_value=None),
            patch.object(zoho_git, "async_playwright") as pw,
            redirect_stdout(buf),
        ):
            pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
            await zoho_git.run_enrichment(MagicMock())
        out = buf.getvalue()
        self.assertIn("Job 99 skipped (fetch_failed, url=https://acme.zohorecruit.in/jobs/Careers/1)", out)
        self.assertIn("Stage 2 skipped 1 unreadable jobs", out)
        self.assertNotIn("SECRET", out)

        # Keka, Workable, Lever, SmartRecruiters, Freshteam log skip reason on missing description.
        empty_page = MagicMock(url="https://example.org/job/1?tok=SECRET")
        empty_page.content = AsyncMock(return_value="<html><body></body></html>")
        empty_page.title = AsyncMock(return_value="Job")
        empty_page.wait_for_selector = AsyncMock()
        empty_page.close = AsyncMock()
        empty_page.locator.return_value.count = AsyncMock(return_value=0)
        empty_page.locator.return_value.first = empty_page.locator.return_value
        empty_page.locator.return_value.all_inner_texts = AsyncMock(return_value=[])
        empty_browser = AsyncMock()
        empty_browser.new_context.return_value.new_page = AsyncMock(return_value=empty_page)

        for mod, fn_name, job_url in [
            (keka_git, "run_stage_2_enrichment", "https://acme.keka.com/jobdetails/1"),
            (workable_git, "run_enrichment", "https://apply.workable.com/acme/j/1"),
            (lever_git, "backfill_pending", "https://jobs.lever.co/acme/1"),
            (smart_git, "run_enrichment", "https://jobs.smartrecruiters.com/acme/1"),
            (freshteam_git, "run_enrichment", "https://acme.freshteam.com/jobs/1"),
        ]:
            buf = io.StringIO()
            extra = (
                [patch.object(mod, "fetch_posting_detail_api", return_value=None)]
                if mod is smart_git
                else []
            )
            with (
                patch.object(mod, "fetch_pending_jobs", return_value=[{"id": 7, "job_url": job_url}])
                if hasattr(mod, "fetch_pending_jobs")
                else patch.object(mod, "select_pending_jobs", return_value=[{"id": 7, "job_url": job_url}]),
                patch.object(mod, "open_pending_job", new_callable=AsyncMock),
                patch.object(mod, "async_playwright") as pw,
                redirect_stdout(buf),
            ):
                pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=empty_browser)
                if extra:
                    with extra[0]:
                        await getattr(mod, fn_name)(MagicMock())
                else:
                    await getattr(mod, fn_name)(MagicMock())
            self.assertIn("empty_or_short_description", buf.getvalue(), mod.__name__)
            self.assertIn(job_url, buf.getvalue(), mod.__name__)
            self.assertNotIn("SECRET", buf.getvalue(), mod.__name__)

    async def test_pipeline_failure_summary_and_backoff_rotation(self):
        now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
        rows = [
            {"id": 1, "created_at": (now - timedelta(days=5)).isoformat(), "updated_at": (now - timedelta(days=5)).isoformat()},
            {"id": 2, "created_at": (now - timedelta(days=5)).isoformat(), "updated_at": (now - timedelta(hours=2)).isoformat()},
            {"id": 3, "created_at": (now - timedelta(days=5)).isoformat(), "updated_at": (now - timedelta(hours=24)).isoformat()},
        ]
        with redirect_stdout(io.StringIO()):
            kept = filter_backoff_jobs(rows, now=now, backoff_hours=18)
        self.assertEqual([r["id"] for r in kept], [1, 3])

        # Backlog rotation prioritizes untouched jobs, then oldest attempted.
        newest_batch = [
            {"id": 10, "created_at": (now - timedelta(days=1)).isoformat(), "updated_at": (now - timedelta(hours=2)).isoformat()},
            {"id": 9, "created_at": (now - timedelta(days=1)).isoformat(), "updated_at": (now - timedelta(hours=20)).isoformat()},
        ]
        oldest_batch = [
            {"id": 5, "created_at": (now - timedelta(days=3)).isoformat(), "updated_at": (now - timedelta(days=3)).isoformat()},
            {"id": 4, "created_at": (now - timedelta(days=4)).isoformat(), "updated_at": (now - timedelta(days=2)).isoformat()},
        ]
        q = MagicMock()
        q.order.return_value = q
        q.limit.return_value = q
        q.execute.side_effect = [MagicMock(data=newest_batch), MagicMock(data=oldest_batch)]
        with redirect_stdout(io.StringIO()):
            selected = select_pending_jobs(lambda: q, limit=2, now=now, backoff_hours=18)
        self.assertEqual([r["id"] for r in selected], [5, 4])

        # Error summary includes exact job id, error type, and sanitized URL.
        batch = EnrichmentBatch(MagicMock(), 1)

        async def fail_worker(_job):
            raise TimeoutError("boom")

        with redirect_stdout(io.StringIO()):
            await batch.run_workers([{"id": 42, "job_url": "https://example.org/j/42?digest=SECRET"}], fail_worker)
            with self.assertRaises(RuntimeError) as ctx:
                batch.finish()
        msg = str(ctx.exception)
        self.assertIn("TimeoutError=1", msg)
        self.assertIn("42:TimeoutError(https://example.org/j/42)", msg)
        self.assertNotIn("SECRET", msg)
