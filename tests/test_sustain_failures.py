import asyncio
import io
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import AsyncMock, MagicMock, patch


def _load_sustain_modules():
    fake_pw = MagicMock()
    with patch.dict(
        sys.modules,
        {"playwright.async_api": fake_pw, "playwright.sync_api": fake_pw},
    ):
        from Sustainability import Eightfold_full, oracle_cloud, oracle_common, smart, workday, zohojobs

        return oracle_cloud, oracle_common, workday, Eightfold_full, zohojobs, smart


class SustainSilentFailureTests(unittest.IsolatedAsyncioTestCase):
    def test_oracle_cloud_matches_plain_oracle_but_not_hcm(self):
        oracle_cloud, *_ = _load_sustain_modules()
        self.assertTrue(oracle_cloud._matches("oracle"))
        self.assertTrue(oracle_cloud._matches("oraclecloud"))
        self.assertTrue(oracle_cloud._matches("oracle cloud"))
        self.assertFalse(oracle_cloud._matches("oracle hcm"))
        self.assertFalse(oracle_cloud._matches("oraclehcm"))
        self.assertFalse(oracle_cloud._matches("oracle_hcm"))

    def test_oracle_plain_api_fast_path_and_ocs_fallback(self):
        _, oracle_common, *_ = _load_sustain_modules()
        oracle_common._COOKIE_JAR_CACHE.clear()
        target = {
            "company": "Apraava",
            "url": "https://iaarcp.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
            "company_sustain_id": 387,
        }
        info = {}
        with (
            patch.object(oracle_common, "_probe_plain_api", side_effect=[False, True]) as probe,
            patch.object(oracle_common, "sync_playwright") as pw,
            patch.object(
                oracle_common,
                "_api_get",
                return_value={"items": [{"TotalJobsCount": 0, "requisitionList": []}]},
            ),
        ):
            records = oracle_common.scrape_company(target, set(), allow_ocs_fallback=True, stats=info)
        self.assertEqual(records, [])
        self.assertEqual(info["status"], "empty")
        self.assertEqual(probe.call_count, 2)
        self.assertIn(".ocs.", probe.call_args_list[1].args[0])
        pw.assert_not_called()

    def test_oracle_all_boards_fail_raises_instead_of_silent_green(self):
        _, oracle_common, *_ = _load_sustain_modules()
        oracle_common._COOKIE_JAR_CACHE.clear()
        rows = [
            {
                "id": 1,
                "company_name": "BrokenCo",
                "jobs_page_url": "https://broken.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
                "ats_detected": "Oracle HCM",
            }
        ]
        buf = io.StringIO()
        with (
            patch.object(oracle_common, "create_supabase_from_env"),
            patch.object(oracle_common, "fetch_all_rows", return_value=rows),
            patch.object(oracle_common, "load_existing_urls", return_value=set()),
            patch.object(oracle_common, "_probe_plain_api", return_value=False),
            patch.object(oracle_common, "_seed_cookies", return_value=False),
            redirect_stdout(buf),
        ):
            with self.assertRaisesRegex(RuntimeError, "All 1 Oracle HCM boards failed"):
                oracle_common.run_oracle(lambda ats: "oracle hcm" in ats, "Oracle HCM", allow_ocs_fallback=True)
        self.assertIn("::warning::[Oracle] Endpoint unresponsive for BrokenCo", buf.getvalue())
        self.assertIn("boards_failed=1", buf.getvalue())

    def test_oracle_offset_zero_api_error_marks_failed(self):
        _, oracle_common, *_ = _load_sustain_modules()
        oracle_common._COOKIE_JAR_CACHE.clear()
        target = {
            "company": "DNV",
            "url": "https://ecyq.fa.em2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs",
            "company_sustain_id": 271,
        }
        info = {}
        buf = io.StringIO()
        with (
            patch.object(oracle_common, "_probe_plain_api", return_value=True),
            patch.object(oracle_common, "_api_get", return_value=None),
            redirect_stdout(buf),
        ):
            records = oracle_common.scrape_company(target, set(), stats=info)
        self.assertEqual(records, [])
        self.assertEqual(info["status"], "failed")
        self.assertEqual(info["api_errors"], 1)
        self.assertIn("Oracle API failed for DNV at offset 0", buf.getvalue())

    def test_workday_canonical_dedupe_and_cxs_parsing(self):
        _, _, workday, *_ = _load_sustain_modules()
        old_url = "https://jll.wd1.myworkdayjobs.com/en-US/jllcareers/job/Bengaluru-KA/ESG-Lead_REQ1?q=india"
        cxs_url = "https://jll.wd1.myworkdayjobs.com/jllcareers/job/Bengaluru-KA/ESG-Lead_REQ1"
        self.assertEqual(workday._canonical_workday_key(old_url), workday._canonical_workday_key(cxs_url))
        self.assertEqual(
            workday._parse_workday_url("https://bsigroup.wd3.myworkdayjobs.com/en-US/BSI_Careers"),
            ("https://bsigroup.wd3.myworkdayjobs.com", "bsigroup", "BSI_Careers"),
        )

        target = {
            "company": "JLL",
            "url": "https://jll.wd1.myworkdayjobs.com/jllcareers",
            "company_sustain_id": 192,
        }
        payload = {
            "total": 2,
            "jobPostings": [
                {"title": "ESG Lead", "externalPath": "/job/Bengaluru-KA/ESG-Lead_REQ1", "locationsText": "Bengaluru", "postedOn": "Posted Today"},
                {"title": "Climate Analyst", "externalPath": "/job/Mumbai/Climate-Analyst_REQ2", "locationsText": "Mumbai", "postedOn": "Posted 2 Days Ago"},
            ],
        }
        existing_urls = {old_url}
        existing_keys = {workday._canonical_workday_key(old_url)}
        with patch.object(workday, "_cxs_request", return_value=payload):
            status, found = workday._discover_via_cxs(target, set(), existing_urls, existing_keys)
        self.assertEqual(status, "ok")
        self.assertEqual([j["title"] for j in found], ["Climate Analyst"])

        detail_resp = {
            "jobPostingInfo": {
                "title": "Climate Analyst",
                "jobDescription": "<p>Lead GHG reporting and net-zero roadmaps.</p>",
                "location": "Mumbai, India",
                "timeType": "Full time",
                "startDate": "2026-12-26",
                "postedOn": "Posted 2 Days Ago",
            }
        }
        with patch.object(workday, "_cxs_request", return_value=detail_resp):
            rec = workday._fetch_detail_cxs(found[0])
        self.assertEqual(rec["published_date"], "2026-12-26")
        self.assertEqual(rec["job_type"], "Full Time")
        self.assertIn("GHG reporting", rec["original_description"])

    def test_workday_isolates_pw_contexts_and_fails_when_all_boards_fail(self):
        _, _, workday, *_ = _load_sustain_modules()
        rows = [
            {"id": 1, "company_name": "BadA", "jobs_page_url": "https://bada.myworkdayjobs.com/Careers", "ats_detected": "Workday"},
            {"id": 2, "company_name": "GoodB", "jobs_page_url": "https://goodb.wd3.myworkdayjobs.com/Careers", "ats_detected": "Workday"},
        ]
        browser = MagicMock()
        ctx1, ctx2 = MagicMock(), MagicMock()
        browser.new_context.side_effect = [ctx1, ctx2]
        buf = io.StringIO()
        with (
            patch.object(workday, "create_supabase_from_env"),
            patch.object(workday, "fetch_all_rows", return_value=rows),
            patch.object(workday, "load_existing_urls", return_value=set()),
            patch.object(workday, "_discover_via_cxs", return_value=("unavailable", [])),
            patch.object(workday, "sync_playwright") as pw,
            patch.object(workday, "discover_jobs_for_company", side_effect=["failed", "empty"]),
            redirect_stdout(buf),
        ):
            pw.return_value.__enter__.return_value.chromium.launch.return_value = browser
            workday.run()
        self.assertEqual(browser.new_context.call_count, 2)
        ctx1.close.assert_called_once()
        ctx2.close.assert_called_once()
        self.assertIn("boards_empty=1, boards_failed=1", buf.getvalue())
        self.assertIn("::warning::1 of 2 Workday boards failed", buf.getvalue())

        browser.new_context.side_effect = [MagicMock(), MagicMock()]
        with (
            patch.object(workday, "create_supabase_from_env"),
            patch.object(workday, "fetch_all_rows", return_value=rows),
            patch.object(workday, "load_existing_urls", return_value=set()),
            patch.object(workday, "_discover_via_cxs", return_value=("unavailable", [])),
            patch.object(workday, "sync_playwright") as pw,
            patch.object(workday, "discover_jobs_for_company", side_effect=["failed", "failed"]),
            redirect_stdout(io.StringIO()),
        ):
            pw.return_value.__enter__.return_value.chromium.launch.return_value = browser
            with self.assertRaisesRegex(RuntimeError, "All 2 Workday boards failed"):
                workday.run()

    def test_zoho_and_eightfold_report_all_boards_failed(self):
        _, _, _, eightfold, zohojobs, smart = _load_sustain_modules()
        zoho_rows = [{"id": 1, "company_name": "ZCo", "jobs_page_url": "https://zco.zohorecruit.in/jobs", "ats_detected": "Zoho Recruit"}]
        buf = io.StringIO()
        with (
            patch.object(zohojobs, "create_supabase_from_env"),
            patch.object(zohojobs, "fetch_all_rows", return_value=zoho_rows),
            patch.object(zohojobs, "load_existing_urls", return_value=set()),
            patch.object(zohojobs, "_http_get_html", return_value=None),
            patch.object(zohojobs, "_fetch_html_pw", new_callable=AsyncMock, return_value=None),
            patch.object(zohojobs, "async_playwright") as pw,
            redirect_stdout(buf),
        ):
            pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=AsyncMock())
            with self.assertRaisesRegex(RuntimeError, "All 1 Zoho boards failed"):
                zohojobs.run()
        self.assertIn("Failed to load ZCo", buf.getvalue())

        ef_rows = [{"id": 1, "company_name": "EFCo", "jobs_page_url": "https://ef.eightfold.ai/careers", "ats_detected": "Eightfold"}]
        browser = MagicMock()
        page = browser.new_context.return_value.new_page.return_value
        page.goto.return_value = MagicMock(status=503)
        with (
            patch.object(eightfold, "create_supabase_from_env"),
            patch.object(eightfold, "fetch_all_rows", return_value=ef_rows),
            patch.object(eightfold, "load_existing_urls", return_value=set()),
            patch.object(eightfold, "sync_playwright") as pw,
            redirect_stdout(io.StringIO()),
        ):
            pw.return_value.__enter__.return_value.chromium.launch.return_value = browser
            with self.assertRaisesRegex(RuntimeError, "All 1 Eightfold boards failed"):
                eightfold.run()

        sr_rows = [{"id": 1, "company_name": "SRCo", "jobs_page_url": "https://jobs.smartrecruiters.com/SRCo", "ats_detected": "SmartRecruiters"}]
        sr_browser = MagicMock()
        sr_page = sr_browser.new_context.return_value.new_page.return_value
        sr_page.goto.side_effect = RuntimeError("boom")
        with (
            patch.object(smart, "create_supabase_from_env"),
            patch.object(smart, "fetch_all_rows", return_value=sr_rows),
            patch.object(smart, "load_existing_urls", return_value=set()),
            patch.object(smart, "_discover_api", return_value=None),
            patch.object(smart, "sync_playwright") as pw,
            redirect_stdout(io.StringIO()),
        ):
            pw.return_value.__enter__.return_value.chromium.launch.return_value = sr_browser
            with self.assertRaisesRegex(RuntimeError, "All 1 SmartRecruiters boards failed"):
                smart.run()
