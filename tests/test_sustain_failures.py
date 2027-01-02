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
        from scraper_utils import parse_posted_date

        with patch.object(workday, "_cxs_request", return_value=detail_resp):
            rec = workday._fetch_detail_cxs(found[0])
        self.assertEqual(rec["published_date"], parse_posted_date("Posted 2 Days Ago", prefer_day_first=False))
        self.assertEqual(rec["job_type"], "Full Time")
        self.assertIn("GHG reporting", rec["original_description"])

        detail_no_posted = {"jobPostingInfo": {**detail_resp["jobPostingInfo"], "postedOn": ""}}
        with patch.object(workday, "_cxs_request", return_value=detail_no_posted):
            rec2 = workday._fetch_detail_cxs({**found[0], "posted_raw": ""})
        self.assertEqual(rec2["published_date"], "2026-12-26")

    def test_workday_requires_real_date_and_open_application(self):
        _, _, wd, *_ = _load_sustain_modules()
        job = dict(company_sustain_id=1, url="https://example.invalid", detail_url="unused", title="ESG Analyst")
        info = dict(jobDescription="Measure emissions", postedOn="Posted 30+ Days Ago")
        with patch.object(wd, "_cxs_request", return_value={"jobPostingInfo": info}):
            self.assertIsNone(wd._fetch_detail_cxs(job))
            info.update(startDate="2026-12-10", endDate="2030-03-11")
            rec = wd._fetch_detail_cxs(job)
            self.assertEqual(rec["published_date"], "2026-12-10")
            self.assertEqual(rec["application_deadline"], "2030-03-11")
            info.update(location="London, UK", additionalLocations=["Hyderabad, India", "Mumbai", "Austin, TX"])
            self.assertEqual(wd._fetch_detail_cxs(job)["location"], "Hyderabad, India; Mumbai")
            info.update(canApply=False)
            self.assertIsNone(wd._fetch_detail_cxs(job))
            info.update(canApply=True, endDate="2026-12-16")
            self.assertIsNone(wd._fetch_detail_cxs(job))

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

    def test_future_dates_rejected_and_workday_falls_back_to_posted_on(self):
        from datetime import datetime, timezone
        from level4.pipeline import resolve_published_date
        from scraper_utils import parse_posted_date

        now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        self.assertIsNone(parse_posted_date("2026-12-31", now=now))
        self.assertIsNone(parse_posted_date("31/12/2026", prefer_day_first=True, now=now))
        self.assertEqual(parse_posted_date("Closing 2026-12-31, posted 2 days ago", now=now), "2026-12-26")
        self.assertEqual(
            resolve_published_date("2026-12-31", "2026-12-30", "2026-12-27T06:00:00Z", now=now),
            "2026-12-27",
        )
        self.assertEqual(
            resolve_published_date("2026-12-31", "2026-12-20", "2026-12-27T06:00:00Z", now=now),
            "2026-12-20",
        )

        _, _, workday, *_ = _load_sustain_modules()
        job = {
            "company_sustain_id": 1,
            "title": "Climate Analyst",
            "url": "https://jll.wd1.myworkdayjobs.com/jllcareers/job/Mumbai/R1",
            "detail_url": "https://jll.wd1.myworkdayjobs.com/wday/cxs/jll/jllcareers/job/Mumbai/R1",
            "location": "Mumbai",
            "posted_raw": "Posted 3 Days Ago",
        }
        detail_resp = {
            "jobPostingInfo": {
                "title": "Climate Analyst",
                "jobDescription": "<p>ESG disclosures</p>",
                "startDate": "2099-12-31",
                "postedOn": "Posted 2 Days Ago",
            }
        }
        with patch.object(workday, "_cxs_request", return_value=detail_resp):
            rec = workday._fetch_detail_cxs(job)
        self.assertLessEqual(rec["published_date"], datetime.now(timezone.utc).date().isoformat())
        self.assertNotEqual(rec["published_date"], "2099-12-31")

    def test_smartrecruiters_descriptions_omit_markdown_hash_headings(self):
        _, _, _, _, _, smart_sus = _load_sustain_modules()
        fake_pw = MagicMock()
        with patch.dict(sys.modules, {"playwright.async_api": fake_pw, "playwright.sync_api": fake_pw}):
            from level4 import smart_git

        job_ad = {
            "sections": {
                "companyDescription": {"text": "<p>Clean energy firm</p>"},
                "jobDescription": {"text": "<p>Build solar plants</p>"},
            }
        }
        for mod in (smart_sus, smart_git):
            text = mod._format_job_ad(job_ad)
            self.assertNotIn("###", text)
            self.assertIn("Company Description\nClean energy firm", text)
            self.assertIn("Job Description\nBuild solar plants", text)

    def test_blocked_pages_mark_failed_not_empty(self):
        fake_pw = MagicMock()
        with patch.dict(sys.modules, {"playwright.async_api": fake_pw, "playwright.sync_api": fake_pw}):
            from level4 import freshteam_git, keka_git, lever_git, smart_git, workable_git

        page = MagicMock(url="https://example.com/careers")
        page.goto.return_value = MagicMock(status=200)
        page.wait_for_selector.side_effect = TimeoutError("no selector")
        page.title.return_value = "Just a moment..."
        page.locator.return_value.all_inner_texts.return_value = []
        page.locator.return_value.count.return_value = 0

        for fn in (
            keka_git.scrape_keka_jobs,
            workable_git.scrape_site,
            freshteam_git.scrape_site,
            lever_git._scrape_site_playwright,
            smart_git._scrape_site_playwright,
        ):
            jobs, status = fn(page, "https://example.com/careers", "sid")
            self.assertEqual((jobs, status), ([], "failed"), fn.__module__)

    def test_oracle_all_details_failed_marks_board_failed(self):
        _, oracle_common, *_ = _load_sustain_modules()
        oracle_common._COOKIE_JAR_CACHE.clear()
        target = {
            "company": "FailDetailCo",
            "url": "https://fd.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
            "company_sustain_id": 99,
        }
        list_resp = {
            "items": [
                {
                    "TotalJobsCount": 1,
                    "requisitionList": [
                        {"Id": "1", "Title": "ESG Manager", "PrimaryLocationCountry": "IN", "PostedDate": "2026-12-20"}
                    ],
                }
            ]
        }
        info = {}
        with (
            patch.object(oracle_common, "_probe_plain_api", return_value=True),
            patch.object(oracle_common, "_api_get", side_effect=[list_resp, None]),
            redirect_stdout(io.StringIO()),
        ):
            records = oracle_common.scrape_company(target, set(), stats=info)
        self.assertEqual(records, [])
        self.assertEqual(info["status"], "failed")
        self.assertEqual(info["detail_errors"], 1)

    def test_eightfold_all_details_failed_and_smart_pw_http_error(self):
        _, _, _, eightfold, _, smart = _load_sustain_modules()
        ef_rows = [{"id": 1, "company_name": "EFCo", "jobs_page_url": "https://ef.eightfold.ai/careers", "ats_detected": "Eightfold"}]
        browser = MagicMock()
        page = browser.new_context.return_value.new_page.return_value
        page.url = "https://ef.eightfold.ai/careers"
        page.goto.return_value = MagicMock(status=200)
        page.title.return_value = "Attention Required"
        page.wait_for_selector.side_effect = TimeoutError("blocked")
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

        sr_page = MagicMock()
        sr_page.goto.return_value = MagicMock(status=503)
        sr_browser = MagicMock()
        sr_browser.new_context.return_value.new_page.return_value = sr_page
        with (
            patch.object(smart, "sync_playwright") as pw,
            redirect_stdout(io.StringIO()),
        ):
            pw.return_value.__enter__.return_value.chromium.launch.return_value = sr_browser
            _, _, pw_failed = smart._scrape_pw_fallback(
                MagicMock(),
                [{"company": "SRCo", "url": "https://jobs.smartrecruiters.com/SRCo", "company_sustain_id": 1}],
                set(),
                set(),
                set(),
                [],
            )
        self.assertEqual(pw_failed, 1)

    def test_lever_future_created_at_falls_back_to_today(self):
        from datetime import datetime, timezone
        fake_pw = MagicMock()
        with patch.dict(sys.modules, {"playwright.async_api": fake_pw, "playwright.sync_api": fake_pw}):
            from level4 import lever_git

        future_ms = datetime(2099, 12, 31, tzinfo=timezone.utc).timestamp() * 1000
        post = {
            "text": "Solar Engineer",
            "hostedUrl": "https://jobs.lever.co/acme/1",
            "createdAt": future_ms,
            "descriptionPlain": "Lead utility solar engineering projects.",
        }
        with patch.object(lever_git, "_get_json_list", return_value=[post]):
            jobs, status = lever_git.fetch_lever_api(MagicMock(), "https://jobs.lever.co/acme", "sid")
        self.assertEqual(status, "success")
        self.assertEqual(jobs[0]["published_date"], datetime.now(timezone.utc).date().isoformat())

    def test_zoho_all_details_failed_raises(self):
        _, _, _, _, zohojobs, _ = _load_sustain_modules()
        rows = [{"id": 1, "company_name": "ZCo", "jobs_page_url": "https://zco.zohorecruit.in/jobs", "ats_detected": "Zoho Recruit"}]
        listing_html = (
            '<tr class="jobDetailRow"><td>Full Time</td><td>ESG Manager</td>'
            '<td>20/12/2026</td><td>Mumbai</td>'
            '<td><a class="jobdetail" href="/jobs/1">View</a></td></tr>'
        )
        with (
            patch.object(zohojobs, "create_supabase_from_env"),
            patch.object(zohojobs, "fetch_all_rows", return_value=rows),
            patch.object(zohojobs, "load_existing_urls", return_value=set()),
            patch.object(zohojobs, "_http_get_html", side_effect=[listing_html, None]),
            patch.object(zohojobs, "_fetch_html_pw", new_callable=AsyncMock, return_value=None),
            patch.object(zohojobs, "async_playwright") as pw,
            redirect_stdout(io.StringIO()),
        ):
            pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=AsyncMock())
            with self.assertRaisesRegex(RuntimeError, "All 1 Zoho detail fetches failed"):
                zohojobs.run()

    def test_scrape_board_key_and_record_sustain_scrapes(self):
        from scraper_utils import record_sustain_scrapes, scrape_board_key

        self.assertEqual(
            scrape_board_key("https://jobs.smartrecruiters.com/Acme"),
            ("jobs.smartrecruiters.com", "acme"),
        )
        self.assertNotEqual(
            scrape_board_key("https://jobs.smartrecruiters.com/Acme"),
            scrape_board_key("https://jobs.smartrecruiters.com/Other"),
        )
        self.assertEqual(
            scrape_board_key("https://jll.wd1.myworkdayjobs.com/en-US/jllcareers"),
            scrape_board_key("https://jll.wd1.myworkdayjobs.com/jllcareers"),
        )
        self.assertEqual(
            scrape_board_key("https://wd3.myworkdaysite.com/en-US/recruiting/acme/Careers"),
            ("wd3.myworkdaysite.com", "acme", "careers"),
        )
        self.assertEqual(
            scrape_board_key("https://iaarcp.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1"),
            ("iaarcp.fa.us2.oraclecloud.com", "cx_1"),
        )
        self.assertEqual(
            scrape_board_key("https://www.farmersforforests.zohorecruit.in/jobs/Careers"),
            ("farmersforforests.zohorecruit.in",),
        )
        self.assertIsNone(scrape_board_key("not-a-url"))

        ats_rows = [
            {"id": "uuid-wd", "ats_url": "https://jll.wd1.myworkdayjobs.com/en-US/jllcareers"},
            {"id": "uuid-sr", "ats_url": "https://jobs.smartrecruiters.com/Acme"},
            {"id": "uuid-amb-1", "ats_url": "https://dup.zohorecruit.in/jobs"},
            {"id": "uuid-amb-2", "ats_url": "https://www.dup.zohorecruit.in/careers"},
        ]
        db = MagicMock()
        obs = [
            {"url": "https://jll.wd1.myworkdayjobs.com/jllcareers", "status": "success"},
            {"url": "https://jobs.smartrecruiters.com/Acme", "status": "empty"},
            {"url": "https://unmapped.myworkdayjobs.com/Careers", "status": "failed"},
            {"url": "https://dup.zohorecruit.in/jobs", "status": "success"},
        ]
        with patch("scraper_utils.fetch_all_rows", return_value=ats_rows), redirect_stdout(io.StringIO()):
            written, unmapped = record_sustain_scrapes(db, obs, label="Test")
        self.assertEqual((written, unmapped), (2, 1))
        payload = db.table.return_value.upsert.call_args.args[0]
        self.assertEqual(
            [(r["ats_website_id"], r["status"]) for r in payload],
            [("uuid-wd", "success"), ("uuid-sr", "empty")],
        )
        self.assertTrue(all({"id", "ats_website_id", "status", "created_at", "updated_at", "finished_at"} == set(r) for r in payload))

        with patch("scraper_utils.fetch_all_rows", return_value=ats_rows):
            with self.assertRaisesRegex(ValueError, "Invalid scrape status"):
                record_sustain_scrapes(db, [{"url": "https://jll.wd1.myworkdayjobs.com/jllcareers", "status": "ok"}])

        with patch("scraper_utils.fetch_all_rows", side_effect=RuntimeError("db down")), redirect_stdout(io.StringIO()):
            self.assertEqual(record_sustain_scrapes(db, obs, label="Test"), (0, 4))

    def test_normalize_scrape_rows_maps_partial_to_failed_without_mutation(self):
        from level4.pipeline import normalize_scrape_rows

        raw = [
            {"id": "1", "ats_website_id": "a", "status": "success"},
            {"id": "2", "ats_website_id": "b", "status": "partial"},
            {"id": "3", "ats_website_id": "c", "status": "empty"},
        ]
        with redirect_stdout(io.StringIO()):
            norm = normalize_scrape_rows(raw)
        self.assertEqual([r["status"] for r in norm], ["success", "failed", "empty"])
        self.assertEqual(raw[1]["status"], "partial")

    def test_sustain_runners_emit_valid_scrape_telemetry_statuses(self):
        _, oracle_common, workday, *_ = _load_sustain_modules()
        oracle_common._COOKIE_JAR_CACHE.clear()
        oracle_rows = [
            {
                "id": 1,
                "company_name": "Apraava",
                "jobs_page_url": "https://iaarcp.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
                "ats_detected": "Oracle HCM",
            }
        ]
        with (
            patch.object(oracle_common, "create_supabase_from_env"),
            patch.object(oracle_common, "fetch_all_rows", return_value=oracle_rows),
            patch.object(oracle_common, "load_existing_urls", return_value=set()),
            patch.object(oracle_common, "scrape_company", side_effect=lambda *a, stats=None, **kw: stats.update(status="ok") or []),
            patch.object(oracle_common, "record_sustain_scrapes", return_value=(0, 1)) as telemetry,
            redirect_stdout(io.StringIO()),
        ):
            oracle_common.run_oracle(lambda _: True, "Oracle HCM")
        self.assertEqual(telemetry.call_args.args[1][0]["status"], "success")

        wd_rows = [{"id": 7, "company_name": "JLL", "jobs_page_url": "https://jll.wd1.myworkdayjobs.com/jllcareers", "ats_detected": "Workday"}]
        discovered_job = {
            "company": "JLL",
            "company_sustain_id": 7,
            "title": "ESG Lead",
            "url": "https://jll.wd1.myworkdayjobs.com/jllcareers/job/Mumbai/R1",
            "detail_url": "https://jll.wd1.myworkdayjobs.com/wday/cxs/jll/jllcareers/job/Mumbai/R1",
            "location": "Mumbai",
            "posted_raw": "Posted Today",
        }
        with (
            patch.object(workday, "create_supabase_from_env"),
            patch.object(workday, "fetch_all_rows", return_value=wd_rows),
            patch.object(workday, "load_existing_urls", return_value=set()),
            patch.object(workday, "_discover_via_cxs", return_value=("ok", [discovered_job])),
            patch.object(workday, "_fetch_detail_cxs", side_effect=RuntimeError("boom")),
            patch.object(workday, "record_sustain_scrapes", return_value=(0, 1)) as telemetry,
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(RuntimeError, "All 1 Workday detail fetches failed"):
                workday.run()
        self.assertEqual(telemetry.call_args.args[1][0]["status"], "failed")

    def test_freshteam_filters_poll_frequency_and_keka_supports_quill(self):
        fake_pw = MagicMock()
        with patch.dict(sys.modules, {"playwright.async_api": fake_pw, "playwright.sync_api": fake_pw}):
            from level4 import freshteam_git, keka_git

        db = MagicMock()
        with (
            patch.object(freshteam_git, "fetch_all_rows", return_value=[{"id": "1", "ats_name": "Freshteam", "ats_url": "https://acme.freshteam.com/jobs", "poll_frequency": "paused"}]),
            patch.object(freshteam_git, "sync_playwright") as pw,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(freshteam_git.run_discovery(db), 0)
        pw.assert_not_called()

        self.assertIn("quill-view-html", keka_git.DESC_SELECTORS)
        self.assertIn(".ql-editor", keka_git.DESC_SELECTORS)

    def test_verifier_regressions_oracle_empty_smart_per_board_workday_none(self):
        _, oracle_common, workday, _, _, smart = _load_sustain_modules()

        # 1. Oracle board with 0 new jobs (already scraped) stays "ok", not "failed".
        oracle_common._COOKIE_JAR_CACHE.clear()
        existing_url = "https://ok.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/1"
        list_resp = {
            "items": [
                {
                    "TotalJobsCount": 1,
                    "requisitionList": [
                        {"Id": "1", "Title": "ESG Manager", "PrimaryLocationCountry": "IN", "PostedDate": "2026-12-20"}
                    ],
                }
            ]
        }
        info = {}
        with (
            patch.object(oracle_common, "_probe_plain_api", return_value=True),
            patch.object(oracle_common, "_api_get", return_value=list_resp),
            redirect_stdout(io.StringIO()),
        ):
            recs = oracle_common.scrape_company(
                {"company": "OkCo", "url": "https://ok.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1", "company_sustain_id": 1},
                {existing_url},
                stats=info,
            )
        self.assertEqual(recs, [])
        self.assertEqual(info["status"], "ok")

        # 2. SmartRecruiters marks board B "failed" even when board A recovers in PW fallback.
        sr_rows = [
            {"id": 1, "company_name": "BoardA", "jobs_page_url": "https://jobs.smartrecruiters.com/BoardA", "ats_detected": "SmartRecruiters"},
            {"id": 2, "company_name": "BoardB", "jobs_page_url": "https://jobs.smartrecruiters.com/BoardB", "ats_detected": "SmartRecruiters"},
        ]
        job_a = {"company_sustain_id": 1, "title": "ESG A", "job_url": "https://jobs.smartrecruiters.com/BoardA/1", "slug": "BoardA", "posting_id": "1", "location": "Mumbai", "job_type": "Full Time", "department": None, "published_date": "2026-12-20"}
        job_b = {"company_sustain_id": 2, "title": "ESG B", "job_url": "https://jobs.smartrecruiters.com/BoardB/2", "slug": "BoardB", "posting_id": "2", "location": "Pune", "job_type": "Full Time", "department": None, "published_date": "2026-12-20"}

        def fake_pw(_sb, _targets, _ex_urls, _ex_ids, _seen, _pending, board_statuses=None, detail_ok=None):
            detail_ok[1] = 1
            return 1, 0, 0

        with (
            patch.object(smart, "create_supabase_from_env"),
            patch.object(smart, "fetch_all_rows", return_value=sr_rows),
            patch.object(smart, "load_existing_urls", return_value=set()),
            patch.object(smart, "_discover_api", side_effect=[[job_a], [job_b]]),
            patch.object(smart, "_fetch_detail_api", return_value=None),
            patch.object(smart, "_scrape_pw_fallback", side_effect=fake_pw),
            patch.object(smart, "record_sustain_scrapes", return_value=(2, 0)) as telemetry,
            redirect_stdout(io.StringIO()),
        ):
            smart.run()
        statuses = {o["url"]: o["status"] for o in telemetry.call_args.args[1]}
        self.assertEqual(statuses["https://jobs.smartrecruiters.com/BoardA"], "success")
        self.assertEqual(statuses["https://jobs.smartrecruiters.com/BoardB"], "failed")

        # 3. Workday board whose CXS detail cleanly returns None (missing desc, no error) stays "success".
        wd_rows = [{"id": 7, "company_name": "JLL", "jobs_page_url": "https://jll.wd1.myworkdayjobs.com/jllcareers", "ats_detected": "Workday"}]
        wd_job = {
            "company": "JLL",
            "company_sustain_id": 7,
            "title": "ESG Lead",
            "url": "https://jll.wd1.myworkdayjobs.com/jllcareers/job/Mumbai/R1",
            "detail_url": "https://jll.wd1.myworkdayjobs.com/wday/cxs/jll/jllcareers/job/Mumbai/R1",
            "location": "Mumbai",
            "posted_raw": "Posted Today",
        }
        with (
            patch.object(workday, "create_supabase_from_env"),
            patch.object(workday, "fetch_all_rows", return_value=wd_rows),
            patch.object(workday, "load_existing_urls", return_value=set()),
            patch.object(workday, "_discover_via_cxs", return_value=("ok", [wd_job])),
            patch.object(workday, "_fetch_detail_cxs", return_value=None),
            patch.object(workday, "record_sustain_scrapes", return_value=(0, 1)) as telemetry,
            redirect_stdout(io.StringIO()),
        ):
            workday.run()
        self.assertEqual(telemetry.call_args.args[1][0]["status"], "success")

    async def test_zoho_skips_pw_on_rendered_html_and_preserves_got_page(self):
        _, _, _, _, zohojobs, _ = _load_sustain_modules()
        fake_pw = MagicMock()
        with patch.dict(sys.modules, {"playwright.async_api": fake_pw, "playwright.sync_api": fake_pw}):
            from level4 import zoho_git

        non_sustain_table = (
            '<table><tr class="jobDetailRow"><td>Full Time</td><td>Accountant</td>'
            '<td>20/12/2026</td><td>Mumbai</td>'
            '<td><a class="jobdetail" href="/jobs/1">View</a></td></tr></table>'
        )
        rows = [{"company_sustain_id": 1, "company": "ZCo", "url": "https://zco.zohorecruit.in/jobs"}]
        with (
            patch.object(zohojobs, "_http_get_html", return_value=non_sustain_table),
            patch.object(zohojobs, "_fetch_html_pw", new_callable=AsyncMock, return_value=None) as pw_fetch,
            patch.object(zohojobs, "async_playwright") as pw,
            redirect_stdout(io.StringIO()),
        ):
            pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=AsyncMock())
            _, _, counts, obs = await zohojobs._run_async(MagicMock(), rows, set())
        pw_fetch.assert_not_awaited()
        self.assertEqual(counts["boards_failed"], 0)
        self.assertEqual(counts["boards_empty"], 1)
        self.assertEqual(obs[0]["status"], "empty")

        shell_html = "<html><body><div>Loading...</div></body></html>"
        with (
            patch.object(zohojobs, "_http_get_html", return_value=shell_html),
            patch.object(zohojobs, "_fetch_html_pw", new_callable=AsyncMock, return_value=None) as pw_fetch,
            patch.object(zohojobs, "async_playwright") as pw,
            redirect_stdout(io.StringIO()),
        ):
            pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=AsyncMock())
            _, _, counts, obs = await zohojobs._run_async(MagicMock(), rows, set())
        pw_fetch.assert_awaited_once()
        self.assertEqual(counts["boards_failed"], 0)
        self.assertEqual(obs[0]["status"], "empty")

        challenge_html = "<html><head><title>Just a moment...</title></head><body>Checking</body></html>"
        with (
            patch.object(zohojobs, "_http_get_html", return_value=challenge_html),
            patch.object(zohojobs, "_fetch_html_pw", new_callable=AsyncMock, return_value=None) as pw_fetch,
            patch.object(zohojobs, "async_playwright") as pw,
            redirect_stdout(io.StringIO()),
        ):
            pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=AsyncMock())
            _, _, counts, obs = await zohojobs._run_async(MagicMock(), rows, set())
        pw_fetch.assert_awaited_once()
        self.assertEqual(counts["boards_failed"], 1)
        self.assertEqual(obs[0]["status"], "failed")

        empty_html = "<html><body><p>0 open jobs available</p></body></html>"
        saved_scrapes = []
        with (
            patch.object(zoho_git, "fetch_all_rows", return_value=[{"id": "1", "ats_name": "Zoho Recruit", "ats_url": "https://zco.zohorecruit.in/jobs"}]),
            patch.object(zoho_git, "_http_get_html", return_value=empty_html),
            patch.object(zoho_git, "_fetch_html_pw", new_callable=AsyncMock, return_value=None) as pw_fetch,
            patch.object(zoho_git, "save_scrapes_and_jobs", side_effect=lambda _db, s, _j: saved_scrapes.extend(s) or 0),
            patch.object(zoho_git, "async_playwright") as pw,
            redirect_stdout(io.StringIO()),
        ):
            pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=AsyncMock())
            self.assertEqual(await zoho_git.run_discovery(MagicMock()), 0)
        pw_fetch.assert_not_awaited()
        self.assertEqual(saved_scrapes[0]["status"], "empty")

    def test_mid_pagination_truncation_and_smart_department_metadata(self):
        _, oracle_common, workday, _, _, smart = _load_sustain_modules()

        # SmartRecruiters: offset 0 OK, offset 100 error -> truncated=True -> status "failed".
        sr_page0 = {
            "totalFound": 150,
            "content": [
                {"id": str(i), "name": "ESG Analyst", "location": {"country": "in"}}
                for i in range(100)
            ],
        }
        sr_rows = [{"id": 1, "company_name": "SRCo", "jobs_page_url": "https://jobs.smartrecruiters.com/SRCo", "ats_detected": "SmartRecruiters"}]
        with (
            patch.object(smart, "create_supabase_from_env"),
            patch.object(smart, "fetch_all_rows", return_value=sr_rows),
            patch.object(smart, "load_existing_urls", return_value=set()),
            patch.object(smart, "_get_json", side_effect=[sr_page0, None]),
            patch.object(smart, "_fetch_detail_api", return_value={"company_sustain_id": 1, "title": "ESG Analyst", "job_url": "https://jobs.smartrecruiters.com/SRCo/0", "location": "India", "job_type": "Full Time", "department": None, "published_date": "2026-12-20", "original_description": "desc", "is_active": True}),
            patch.object(smart, "upsert_jobs_batched", return_value=(1, 0)),
            patch.object(smart, "record_sustain_scrapes", return_value=(1, 0)) as telemetry,
            redirect_stdout(io.StringIO()),
        ):
            smart.run()
        self.assertEqual(telemetry.call_args.args[1][0]["status"], "failed")

        # Workday: offset 0 OK, offset 20 error -> "partial" -> scrape status "failed".
        wd_page0 = {
            "total": 40,
            "jobPostings": [
                {"title": "Solar Engineer", "externalPath": f"/job/Mumbai/R{i}", "locationsText": "Mumbai"}
                for i in range(20)
            ],
        }
        wd_target = {"company": "WDCo", "url": "https://wd.wd1.myworkdayjobs.com/Careers", "company_sustain_id": 2}
        with patch.object(workday, "_cxs_request", side_effect=[wd_page0, None]), redirect_stdout(io.StringIO()):
            wd_status, wd_jobs = workday._discover_via_cxs(wd_target, set(), set(), set())
        self.assertEqual(wd_status, "partial")
        self.assertEqual(len(wd_jobs), 20)

        # Oracle: offset 0 OK, offset 100 error -> stats["status"] == "partial".
        oracle_common._COOKIE_JAR_CACHE.clear()
        ora_page0 = {
            "items": [
                {
                    "TotalJobsCount": 150,
                    "requisitionList": [
                        {"Id": str(i), "Title": "Analyst", "PrimaryLocationCountry": "IN"}
                        for i in range(100)
                    ],
                }
            ]
        }
        info = {}
        with (
            patch.object(oracle_common, "_probe_plain_api", return_value=True),
            patch.object(oracle_common, "_api_get", side_effect=[ora_page0, None]),
            redirect_stdout(io.StringIO()),
        ):
            oracle_common.scrape_company(
                {"company": "OraCo", "url": "https://ora.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1", "company_sustain_id": 3},
                set(),
                stats=info,
            )
        self.assertEqual(info["status"], "partial")

        # SmartRecruiters Playwright fallback must NOT copy meta[itemprop="industry"] into department.
        sr_page = MagicMock()
        sr_page.goto.return_value = MagicMock(status=200)
        sr_page.content.return_value = (
            '<meta itemprop="industry" content="Financial Services">'
            '<script type="application/ld+json">{"@type":"JobPosting","description":"<p>ESG work</p>"}</script>'
        )
        empty_loc = MagicMock()
        empty_loc.count.return_value = 0
        empty_loc.first = empty_loc
        industry_loc = MagicMock()
        industry_loc.count.return_value = 1
        industry_loc.get_attribute.return_value = "Financial Services"
        industry_loc.first = industry_loc
        sr_page.locator.side_effect = lambda sel: industry_loc if "industry" in sel else empty_loc
        sr_browser = MagicMock()
        sr_browser.new_context.return_value.new_page.return_value = sr_page
        saved_batches = []
        with (
            patch.object(smart, "sync_playwright") as pw,
            patch.object(smart, "upsert_jobs_batched", side_effect=lambda _sb, _t, rows, **kw: saved_batches.extend(rows) or (len(rows), 0)),
        ):
            pw.return_value.__enter__.return_value.chromium.launch.return_value = sr_browser
            smart._scrape_pw_fallback(
                MagicMock(),
                [],
                set(),
                set(),
                set(),
                [{"company_sustain_id": 1, "title": "ESG Lead", "job_url": "https://jobs.smartrecruiters.com/SRCo/1"}],
            )
        self.assertEqual(len(saved_batches), 1)
        self.assertIsNone(saved_batches[0]["department"])
        self.assertEqual(saved_batches[0]["industry"], "Financial Services")

    def test_workable_and_keka_fail_only_when_all_boards_fail(self):
        import importlib

        with patch.dict(sys.modules, {"playwright.async_api": MagicMock(), "playwright.sync_api": MagicMock()}):
            workable_mod = importlib.import_module("Sustainability.workable")
            keka_mod = importlib.import_module("Sustainability.keka")

        rows = [
            {"id": 1, "company_name": "A", "jobs_page_url": "https://apply.workable.com/a/", "ats_detected": "workable"},
            {"id": 2, "company_name": "B", "jobs_page_url": "https://apply.workable.com/b/", "ats_detected": "workable"},
        ]
        for mod, label, statuses, should_raise in [
            (workable_mod, "Workable", [403, 500], True),
            (workable_mod, "Workable", [403, 200], False),
            (keka_mod, "Keka", [403, 500], True),
            (keka_mod, "Keka", [403, 200], False),
        ]:
            mod_rows = [dict(r, ats_detected=label.lower()) for r in rows]
            page = MagicMock()
            page.goto.side_effect = [MagicMock(status=s) for s in statuses]
            page.wait_for_selector.side_effect = RuntimeError("empty")
            browser = MagicMock()
            browser.new_context.return_value.new_page.return_value = page
            with (
                patch.object(mod, "create_supabase_from_env"),
                patch.object(mod, "fetch_all_rows", return_value=mod_rows),
                patch.object(mod, "load_existing_urls", return_value=set()),
                patch.object(mod, "sync_playwright") as pw,
                patch.object(mod, "inspect_page_issue", return_value=("empty", "")),
                patch.object(mod, "record_sustain_scrapes"),
                redirect_stdout(io.StringIO()),
            ):
                pw.return_value.__enter__.return_value.chromium.launch.return_value = browser
                if should_raise:
                    with self.assertRaisesRegex(RuntimeError, f"All 2 {label} boards failed"):
                        mod.run()
                else:
                    mod.run()

    def test_smart_preserves_industry_in_api(self):
        _, _, _, _, _, smart = _load_sustain_modules()
        target = {"company_sustain_id": 1, "url": "https://jobs.smartrecruiters.com/SRCo"}
        page0 = {
            "totalFound": 1,
            "content": [{"id": "1", "name": "ESG Lead", "location": {"country": "in"}, "industry": {"label": "Energy"}}],
        }
        with patch.object(smart, "_get_json", return_value=page0):
            found = smart._discover_api(target, set(), set(), set())
        self.assertEqual(found[0]["industry"], "Energy")
        detail = {
            "location": {"country": "in"},
            "jobAd": {"sections": {"jobDescription": {"text": "<p>Lead ESG reporting across sites.</p>"}}},
            "industry": {"label": "Clean Energy"},
        }
        with patch.object(smart, "_get_json", return_value=detail):
            rec = smart._fetch_detail_api(found[0])
        self.assertEqual(rec["industry"], "Clean Energy")

    def test_workday_cxs_s21_404_and_dns_skip_playwright_fallback(self):
        import requests as req
        _, _, workday, *_ = _load_sustain_modules()
        target = {"id": 1, "company": "DeadWD", "url": "https://dead.wd1.myworkdayjobs.com/en-US/Careers", "company_sustain_id": 1}

        s_404 = MagicMock()
        r_404 = MagicMock(status_code=404)
        r_404.json.return_value = {"errorCode": "S21", "message": "not found: Job_Posting_Site_ID=Careers"}
        s_404.post.return_value = r_404
        with (
            patch.object(workday, "_cxs_session", return_value=s_404),
            patch.object(workday.time, "sleep") as sleep,
            redirect_stdout(io.StringIO()),
        ):
            st_404, jobs_404 = workday._discover_via_cxs(target, set(), set(), set())
        self.assertEqual((st_404, jobs_404), ("not_found", []))
        self.assertEqual(s_404.post.call_count, 1)
        sleep.assert_not_called()

        s_dns = MagicMock()
        s_dns.post.side_effect = req.exceptions.ConnectionError(
            "HTTPSConnectionPool(host='yokogawa.myworkdayjobs.com', port=443): Failed to resolve 'yokogawa.myworkdayjobs.com'"
        )
        with (
            patch.object(workday, "_cxs_session", return_value=s_dns),
            patch.object(workday.time, "sleep") as sleep,
            redirect_stdout(io.StringIO()),
        ):
            st_dns, jobs_dns = workday._discover_via_cxs(target, set(), set(), set())
        self.assertEqual((st_dns, jobs_dns), ("dns_error", []))
        self.assertEqual(s_dns.post.call_count, 1)
        sleep.assert_not_called()

        for fake_status, expected_reason in (("not_found", "http_404_s21"), ("dns_error", "dns_error")):
            buf = io.StringIO()
            with (
                patch.object(workday, "create_supabase_from_env"),
                patch.object(workday, "fetch_all_rows", return_value=[{
                    "id": 1, "company_name": "DeadWD", "jobs_page_url": target["url"], "ats_detected": "Workday",
                }]),
                patch.object(workday, "load_existing_urls", return_value=set()),
                patch.object(workday, "_discover_via_cxs", return_value=(fake_status, [])),
                patch.object(workday, "sync_playwright") as pw,
                patch.object(workday, "record_sustain_scrapes") as telemetry,
                redirect_stdout(buf),
            ):
                with self.assertRaisesRegex(RuntimeError, "All 1 Workday boards failed"):
                    workday.run()
            pw.assert_not_called()
            self.assertEqual(telemetry.call_args.args[1][0]["reason"], expected_reason)
            self.assertIn("Skipping Playwright fallback", buf.getvalue())

    def test_workday_429_retry_after_cap_and_adaptive_cooldown(self):
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        _, _, workday, *_ = _load_sustain_modules()

        # 1. Long Retry-After (> CXS_RETRY_AFTER_CAP) fails fast and stores hint on thread-local.
        session = MagicMock()
        session.post.return_value = MagicMock(status_code=429, headers={"Retry-After": "120"})
        with (
            patch.object(workday, "_cxs_session", return_value=session),
            patch.object(workday.time, "sleep") as sleep,
            redirect_stdout(io.StringIO()),
        ):
            res = workday._cxs_request("POST", "https://wd.wd1.myworkdayjobs.com/wday/cxs/wd/s/jobs", {"limit": 20})
        self.assertIsNone(res)
        self.assertEqual(session.post.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(workday._THREAD_LOCAL.last_status, 429)
        self.assertEqual(workday._THREAD_LOCAL.last_retry_after, 120.0)

        # 2. HTTP-date Retry-After within cap is honored.
        http_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=7), usegmt=True)
        session.post.reset_mock()
        session.post.side_effect = [
            MagicMock(status_code=429, headers={"retry-after": http_date}),
            MagicMock(status_code=200, json=lambda: {"jobPostings": []}),
        ]
        with (
            patch.object(workday, "_cxs_session", return_value=session),
            patch.object(workday.time, "sleep") as sleep,
            patch("scraper_utils.random.uniform", return_value=0.1),
        ):
            res = workday._cxs_request("POST", "https://wd.wd1.myworkdayjobs.com/wday/cxs/wd/s/jobs", {"limit": 20})
        self.assertEqual(res, {"jobPostings": []})
        self.assertTrue(5.0 <= sleep.call_args.args[0] <= workday.CXS_RETRY_AFTER_CAP)

        # 3. run() applies adaptive cooldown honoring Retry-After, resets on ok, skips cooldown on 404 S21,
        #    and cools down after mid-pagination 429 (partial + last_status == 429).
        rows = [
            {"id": i, "company_name": f"W{i}", "jobs_page_url": f"https://w{i}.wd1.myworkdayjobs.com/Careers", "ats_detected": "Workday"}
            for i in range(6)
        ]
        outcomes = [
            ("rate_limited", [], 429, 45.0),
            ("not_found", [], 404, None),
            ("rate_limited", [], 429, None),
            ("ok", [], 200, None),
            ("partial", [], 429, 25.0),
            ("empty", [], 200, None),
        ]
        idx = 0

        def fake_discover(*_args):
            nonlocal idx
            st, jobs, last_status, retry_after = outcomes[idx]
            idx += 1
            workday._THREAD_LOCAL.last_status = last_status
            workday._THREAD_LOCAL.last_retry_after = retry_after
            return st, jobs

        with (
            patch.object(workday, "create_supabase_from_env"),
            patch.object(workday, "fetch_all_rows", return_value=rows),
            patch.object(workday, "load_existing_urls", return_value=set()),
            patch.object(workday, "_discover_via_cxs", side_effect=fake_discover),
            patch.object(workday, "record_sustain_scrapes"),
            patch.object(workday.time, "sleep") as sleep,
            patch.object(workday.random, "uniform", side_effect=[1.0, 0.5, 1.0, 0.5, 1.0]),
            redirect_stdout(io.StringIO()),
        ):
            workday.run()

        self.assertEqual([c.args[0] for c in sleep.call_args_list], [46.0, 1.5, 41.0, 1.5, 26.0])

        # 4. Exhausting CXS_MAX_TOTAL_COOLDOWN marks remaining boards failed (http_429_skipped).
        with (
            patch.object(workday, "CXS_MAX_TOTAL_COOLDOWN", 60.0),
            patch.object(workday, "create_supabase_from_env"),
            patch.object(workday, "fetch_all_rows", return_value=rows[:4]),
            patch.object(workday, "load_existing_urls", return_value=set()),
            patch.object(
                workday,
                "_discover_via_cxs",
                side_effect=lambda *_a: (setattr(workday._THREAD_LOCAL, "last_status", 429) or ("rate_limited", [])),
            ) as discover_mock,
            patch.object(workday, "record_sustain_scrapes") as telemetry,
            patch.object(workday.time, "sleep") as sleep,
            patch.object(workday.random, "uniform", return_value=0.0),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(RuntimeError, "All 4 Workday boards failed"):
                workday.run()

        # W0: 429 -> sleep 20 (total 20); W1: 429 -> sleep 40 (total 60); W2: 429 -> budget exhausted -> W3 skipped.
        self.assertEqual(discover_mock.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [20.0, 40.0])
        reasons = [obs["reason"] for obs in telemetry.call_args.args[1]]
        self.assertEqual(reasons, ["http_429", "http_429", "http_429", "http_429_skipped"])
