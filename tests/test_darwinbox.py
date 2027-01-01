import io
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import AsyncMock, MagicMock, patch

from scraper_utils import PageGone, classify_page_issue, confirm_rendered_closure


def _load_darwinbox():
    with patch.dict(
        sys.modules,
        {"playwright.async_api": MagicMock(), "playwright.sync_api": MagicMock()},
    ):
        from level4 import darwinbox_git

        return darwinbox_git


def _load_sustain_darwinbox():
    with patch.dict(
        sys.modules,
        {"playwright.async_api": MagicMock(), "playwright.sync_api": MagicMock()},
    ):
        from Sustainability import darwinbox as sustain_darwinbox

        return sustain_darwinbox


class DarwinboxTests(unittest.IsolatedAsyncioTestCase):
    def test_classify_page_issue(self):
        self.assertEqual(
            classify_page_issue("https://acme.darwinbox.in/allJobs", challenge_visible=True),
            "challenge",
        )
        self.assertEqual(
            classify_page_issue("https://acme.darwinbox.in/allJobs", title="Just a moment..."),
            "challenge",
        )
        self.assertEqual(
            classify_page_issue(
                "https://acme.darwinbox.in/login",
                headings=["Verify you are human"],
            ),
            "challenge",
        )
        self.assertEqual(
            classify_page_issue("https://acme.darwinbox.in/ms/candidatev2/login"),
            "login_redirect",
        )
        self.assertEqual(
            classify_page_issue("https://acme.darwinbox.in/user/login"),
            "login_redirect",
        )
        self.assertEqual(
            classify_page_issue("https://acuitykp.okta.com/app/sso/saml"),
            "login_redirect",
        )
        self.assertEqual(
            classify_page_issue("https://login.microsoftonline.com/tenant/saml2"),
            "login_redirect",
        )
        self.assertEqual(
            classify_page_issue("https://acme.darwinbox.in/ms/candidatev2/error-page/not-allowed"),
            "not_allowed",
        )
        self.assertEqual(
            classify_page_issue("https://acme.darwinbox.com/ms/candidatev2/main/error-page/not-allowed/"),
            "not_allowed",
        )
        self.assertEqual(
            classify_page_issue("https://example.org/ms/candidatev2/error-page/not-allowed"),
            "timeout",
        )
        self.assertEqual(
            classify_page_issue("https://acme.darwinbox.in/jobs/login-engineer"),
            "timeout",
        )
        self.assertEqual(
            classify_page_issue(
                "https://acme.darwinbox.in/allJobs",
                body_text="0 Open jobs available",
                board=True,
            ),
            "empty",
        )
        self.assertEqual(
            classify_page_issue(
                "https://acme.darwinbox.in/allJobs",
                body_text="No jobs found",
                board=True,
            ),
            "empty",
        )
        self.assertEqual(
            classify_page_issue(
                "https://acme.darwinbox.in/allJobs",
                body_text="No open positions? Join our talent community!",
                board=True,
            ),
            "timeout",
        )
        self.assertEqual(
            classify_page_issue(
                "https://acme.darwinbox.in/allJobs",
                body_text="no job description",
                board=True,
            ),
            "timeout",
        )
        self.assertEqual(
            classify_page_issue(
                "https://acme.darwinbox.in/jobDetails/1",
                title="Engineer",
                body_text="0 Open jobs available",
                board=False,
            ),
            "timeout",
        )
        # Body text on a job detail mentioning "security check" must not trigger challenge.
        self.assertEqual(
            classify_page_issue(
                "https://acme.darwinbox.in/jobDetails/1",
                title="Engineer",
                body_text="Candidates must pass a security check.",
                board=False,
            ),
            "timeout",
        )

    def test_scrape_site_distinguishes_empty_challenge_retries_and_permanent_404(self):
        darwinbox_git = _load_darwinbox()
        url = "https://acme.darwinbox.in/ms/candidatev2/main/careers/allJobs"

        page = MagicMock(url=url)
        page.goto.side_effect = [RuntimeError("net::ERR_ABORTED"), MagicMock(status=200)]
        page.wait_for_function.side_effect = TimeoutError("timeout")
        page.title.return_value = "Careers"
        page.locator.return_value.count.return_value = 0
        page.locator.return_value.all_inner_texts.return_value = []
        page.locator.return_value.inner_text.return_value = "0 Open jobs available"
        buf = io.StringIO()
        with redirect_stdout(buf):
            jobs, status = darwinbox_git.scrape_site(page, url, "s1")
        self.assertEqual((jobs, status), ([], "empty"))
        self.assertEqual(page.goto.call_count, 2)
        self.assertIn("empty", buf.getvalue())

        page = MagicMock(url=url)
        page.goto.return_value = MagicMock(status=200)
        page.wait_for_function.side_effect = TimeoutError("timeout")
        page.title.return_value = "Just a moment..."
        page.locator.return_value.count.return_value = 0
        page.locator.return_value.all_inner_texts.return_value = []
        page.locator.return_value.inner_text.return_value = ""
        buf = io.StringIO()
        with redirect_stdout(buf):
            jobs, status = darwinbox_git.scrape_site(page, url, "s1")
        self.assertEqual((jobs, status), ([], "blocked"))
        self.assertIn("challenge", buf.getvalue())

        # Access blocks (HTTP 401/403, SSO, not-allowed) return blocked without retrying.
        for code in (401, 403):
            page = MagicMock(url=url)
            page.goto.return_value = MagicMock(status=code)
            buf = io.StringIO()
            with redirect_stdout(buf):
                jobs, status = darwinbox_git.scrape_site(page, url, "s1")
            self.assertEqual((jobs, status), ([], "blocked"))
            self.assertEqual(page.goto.call_count, 1)
            self.assertIn(f"http_{code}", buf.getvalue())

        for blocked_url, expected in (
            ("https://acuitykp.okta.com/app/sso/saml", "login_redirect"),
            ("https://acme.darwinbox.in/ms/candidatev2/error-page/not-allowed", "not_allowed"),
        ):
            page = MagicMock(url=blocked_url)
            page.goto.return_value = MagicMock(status=200)
            page.wait_for_function.side_effect = TimeoutError("timeout")
            page.title.return_value = ""
            page.locator.return_value.count.return_value = 0
            page.locator.return_value.all_inner_texts.return_value = []
            page.locator.return_value.inner_text.return_value = ""
            buf = io.StringIO()
            with redirect_stdout(buf):
                jobs, status = darwinbox_git.scrape_site(page, url, "s1")
            self.assertEqual((jobs, status), ([], "blocked"))
            self.assertIn(expected, buf.getvalue())

        # Double navigation failure logs warning and returns failed.
        page = MagicMock(url=url)
        page.goto.side_effect = [RuntimeError("net::ERR_ABORTED"), RuntimeError("net::ERR_ABORTED")]
        buf = io.StringIO()
        with redirect_stdout(buf):
            jobs, status = darwinbox_git.scrape_site(page, url, "s1")
        self.assertEqual((jobs, status), ([], "failed"))
        self.assertEqual(page.goto.call_count, 2)
        self.assertIn("::warning::Error reaching", buf.getvalue())

        # Permanent 404 is not retried.
        page = MagicMock(url=url)
        page.goto.return_value = MagicMock(status=404)
        buf = io.StringIO()
        with redirect_stdout(buf):
            jobs, status = darwinbox_git.scrape_site(page, url, "s1")
        self.assertEqual((jobs, status), ([], "failed"))
        self.assertEqual(page.goto.call_count, 1)

    async def test_confirm_rendered_closure_edges(self):
        url = "https://acme.darwinbox.in/ms/candidatev2/main/careers/jobDetails/1"
        closed = ["This job is no longer available."]
        with patch("scraper_utils.asyncio.sleep", new_callable=AsyncMock):
            # Confirmed across both follow-up checks.
            page = MagicMock(url=url)
            page.goto = AsyncMock(return_value=MagicMock(status=200))
            page.wait_for_selector = AsyncMock()
            page.wait_for_timeout = AsyncMock()
            page.locator.return_value.all_inner_texts = AsyncMock(return_value=closed)
            with self.assertRaises(PageGone):
                await confirm_rendered_closure(page, url, timeout=1000)
            self.assertEqual(page.goto.await_count, 2)

            # Non-closed heading short-circuits after 1 goto and 1 re-check wait.
            page.goto.reset_mock()
            page.wait_for_timeout.reset_mock()
            page.locator.return_value.all_inner_texts = AsyncMock(return_value=["Senior Engineer"])
            self.assertIsNone(await confirm_rendered_closure(page, url, timeout=1000))
            self.assertEqual(page.goto.await_count, 1)
            self.assertEqual(page.wait_for_timeout.await_count, 1)

            # Delayed closed heading appearing only after 1500ms wait still confirms.
            page.goto.reset_mock()
            page.locator.return_value.all_inner_texts = AsyncMock(
                side_effect=[["Company"], closed, closed]
            )
            with self.assertRaises(PageGone):
                await confirm_rendered_closure(page, url, timeout=1000)
            self.assertEqual(page.goto.await_count, 2)

            # Mixed: check #2 closed, check #3 open -> does not raise.
            page.goto.reset_mock()
            page.locator.return_value.all_inner_texts = AsyncMock(
                side_effect=[closed, ["Open"], ["Open"]]
            )
            self.assertIsNone(await confirm_rendered_closure(page, url, timeout=1000))
            self.assertEqual(page.goto.await_count, 2)

            # HTTP 404/410 confirm closure; transient/auth errors and exceptions abort safely.
            for statuses, should_raise in [
                ([404, 410], True),
                ([404, 503], False),
                ([403], False),
                ([429], False),
            ]:
                page.goto = AsyncMock(side_effect=[MagicMock(status=s) for s in statuses])
                if should_raise:
                    with self.assertRaises(PageGone):
                        await confirm_rendered_closure(page, url, timeout=1000)
                else:
                    self.assertIsNone(await confirm_rendered_closure(page, url, timeout=1000))

            page.goto = AsyncMock(return_value=None)
            self.assertIsNone(await confirm_rendered_closure(page, url, timeout=1000))
            page.goto = AsyncMock(side_effect=TimeoutError("nav"))
            self.assertIsNone(await confirm_rendered_closure(page, url, timeout=1000))
            page.goto = AsyncMock(return_value=MagicMock(status=200))
            page.wait_for_selector = AsyncMock(side_effect=TimeoutError("sel"))
            self.assertIsNone(await confirm_rendered_closure(page, url, timeout=1000))
            page.wait_for_selector = AsyncMock()
            page.locator.return_value.all_inner_texts = AsyncMock(side_effect=RuntimeError("detached"))
            self.assertIsNone(await confirm_rendered_closure(page, url, timeout=1000))

    async def test_small_unreadable_batch_warns_but_large_batch_fails(self):
        scraper = _load_darwinbox()
        url = "https://acme.darwinbox.in/jobs/1"
        for size in (3, 4):
            jobs = [{"id": i, "job_url": url} for i in range(size)]
            db = MagicMock()
            browser = AsyncMock()
            page = browser.new_context.return_value.new_page.return_value
            page.url = url
            page.wait_for_selector.side_effect = TimeoutError()
            buf = io.StringIO()
            with (
                patch.object(scraper, "fetch_pending_jobs", return_value=jobs),
                patch.object(scraper, "navigate_pending", new_callable=AsyncMock, return_value=MagicMock(status=200)),
                patch.object(scraper, "has_closed_heading", return_value=False),
                patch.object(scraper, "inspect_page_issue_async", return_value=("timeout", "")),
                patch.object(scraper, "async_playwright") as playwright,
                redirect_stdout(buf),
            ):
                playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
                if size == 3:
                    await scraper.run_enrichment(db)
                    self.assertIn("skipped 3 unreadable jobs", buf.getvalue())
                else:
                    with self.assertRaisesRegex(RuntimeError, "No descriptions saved"):
                        await scraper.run_enrichment(db)
            updates = [c.args[0] for c in db.table.return_value.update.call_args_list]
            self.assertEqual(len(updates), size)
            self.assertTrue(all(set(u) == {"updated_at"} for u in updates))
            self.assertEqual(browser.new_context.await_count, size)
            self.assertEqual(browser.new_context.return_value.close.await_count, size)

    async def test_enrichment_retires_confirmed_closed_and_logs_skips(self):
        darwinbox_git = _load_darwinbox()
        url = "https://acme.darwinbox.in/ms/candidatev2/main/careers/jobDetails/1"

        def make_browser(page):
            browser = AsyncMock()
            browser.new_context.return_value.new_page = AsyncMock(return_value=page)
            return browser

        # Confirmed client-side closed job gets retired cleanly.
        page = MagicMock(url=url)
        page.goto = AsyncMock(return_value=MagicMock(status=200))
        page.wait_for_selector = AsyncMock(side_effect=[TimeoutError(), TimeoutError(), None, None])
        page.wait_for_timeout = AsyncMock()
        page.close = AsyncMock()
        page.title = AsyncMock(return_value="Careers")
        page.locator.return_value.all_inner_texts = AsyncMock(
            return_value=["This job is no longer available."]
        )
        page.locator.return_value.count = AsyncMock(return_value=0)
        db = MagicMock()
        db.table.return_value.update.return_value.eq.return_value.eq.return_value.is_.return_value.execute.return_value.data = [
            {"id": 1}
        ]
        with (
            patch("scraper_utils.asyncio.sleep", new_callable=AsyncMock),
            patch.object(darwinbox_git, "fetch_pending_jobs", return_value=[{"id": 1, "job_url": url}]),
            patch.object(darwinbox_git, "navigate_pending", new_callable=AsyncMock, return_value=MagicMock(status=200)),
            patch.object(darwinbox_git, "async_playwright") as playwright,
        ):
            playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(
                return_value=make_browser(page)
            )
            await darwinbox_git.run_enrichment(db)
        db.table.return_value.update.assert_called_once()
        self.assertFalse(db.table.return_value.update.call_args.args[0]["is_active"])

        # Challenge, unconfirmed_closed, empty_or_short_description, and invalid_url all log and fail loudly.
        pages = {}

        async def new_page():
            return pages["queue"].pop(0)

        challenge_page = MagicMock(url=url)
        challenge_page.wait_for_selector = AsyncMock(side_effect=[TimeoutError(), TimeoutError()])
        challenge_page.close = AsyncMock()
        challenge_page.title = AsyncMock(return_value="Verify you are human")
        challenge_page.locator.return_value.all_inner_texts = AsyncMock(return_value=[])
        challenge_page.locator.return_value.count = AsyncMock(return_value=1)

        unconfirmed_page = MagicMock(url=url)
        unconfirmed_page.goto = AsyncMock(return_value=MagicMock(status=200))
        unconfirmed_page.wait_for_selector = AsyncMock(side_effect=[TimeoutError(), TimeoutError(), None])
        unconfirmed_page.wait_for_timeout = AsyncMock()
        unconfirmed_page.close = AsyncMock()
        unconfirmed_page.title = AsyncMock(return_value="Careers")
        unconfirmed_page.locator.return_value.all_inner_texts = AsyncMock(
            side_effect=[["This job is no longer available."], ["Open"], ["Open"]]
        )
        unconfirmed_page.locator.return_value.count = AsyncMock(return_value=0)

        short_page = MagicMock(url=url)
        short_page.wait_for_selector = AsyncMock()
        short_page.close = AsyncMock()
        short_page.title = AsyncMock(return_value="Role")
        short_page.locator.return_value.all_inner_texts = AsyncMock(return_value=[])
        short_page.locator.return_value.count = AsyncMock(return_value=0)

        pages["queue"] = [challenge_page, unconfirmed_page, short_page]
        browser = AsyncMock()
        browser.new_context.return_value.new_page = AsyncMock(side_effect=new_page)
        db = MagicMock()
        jobs = [
            {"id": 9, "job_url": url},
            {"id": 10, "job_url": url},
            {"id": 11, "job_url": url},
            {"id": 12, "job_url": "not-a-url"},
        ]
        buf = io.StringIO()
        with (
            patch("scraper_utils.asyncio.sleep", new_callable=AsyncMock),
            patch.object(darwinbox_git, "fetch_pending_jobs", return_value=jobs),
            patch.object(darwinbox_git, "navigate_pending", new_callable=AsyncMock, return_value=MagicMock(status=200)),
            patch.object(
                darwinbox_git,
                "extract_details_async",
                new_callable=AsyncMock,
                return_value={"original_description": None},
            ),
            patch.object(darwinbox_git, "async_playwright") as playwright,
            redirect_stdout(buf),
        ):
            playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(
                return_value=browser
            )
            with self.assertRaisesRegex(RuntimeError, "No descriptions saved"):
                await darwinbox_git.run_enrichment(db)
        updates = [c.args[0] for c in db.table.return_value.update.call_args_list]
        self.assertTrue(all(set(u) == {"updated_at"} for u in updates))
        out = buf.getvalue()
        self.assertIn("challenge=1", out)
        self.assertIn("empty_or_short_description=1", out)
        self.assertIn("invalid_url=1", out)
        self.assertIn("unconfirmed_closed=1", out)

    async def test_sustain_darwinbox_logs_http_status_and_fails_when_all_boards_fail(self):
        sustain = _load_sustain_darwinbox()
        url = "https://acme.darwinbox.in/ms/candidatev2/main/careers/jobDetails/1"
        page = MagicMock(url=url)
        page.goto = AsyncMock(return_value=MagicMock(status=404))
        page.close = AsyncMock()
        browser = AsyncMock()
        browser.new_context.return_value.new_page = AsyncMock(return_value=page)
        buf = io.StringIO()
        with (
            patch.object(sustain, "async_playwright") as playwright,
            redirect_stdout(buf),
        ):
            playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(
                return_value=browser
            )
            saved, failed = await sustain._fetch_details(MagicMock(), [{"url": url}])
        self.assertEqual((saved, failed), (0, 0))
        page.wait_for_selector.assert_not_called()
        self.assertIn("Detail skips: http_404=1", buf.getvalue())

        sync_page = MagicMock(url="https://acme.darwinbox.in/ms/candidatev2/main/careers/allJobs")
        sync_page.goto.return_value = MagicMock(status=404)
        sync_browser = MagicMock()
        sync_browser.new_context.return_value.new_page.return_value = sync_page
        with (
            patch.object(sustain, "create_supabase_from_env"),
            patch.object(
                sustain,
                "fetch_all_rows",
                return_value=[
                    {
                        "id": 1,
                        "company_name": "Acme",
                        "jobs_page_url": sync_page.url,
                        "ats_detected": "darwinbox",
                    }
                ],
            ),
            patch.object(sustain, "load_existing_urls", return_value=set()),
            patch.object(sustain, "sync_playwright") as sync_pw,
            redirect_stdout(io.StringIO()),
        ):
            sync_pw.return_value.__enter__.return_value.chromium.launch.return_value = sync_browser
            with self.assertRaisesRegex(RuntimeError, "Job board visits failed: 1"):
                sustain.run()

    def test_darwinbox_discovery_warns_when_blocked_and_keeps_db_status(self):
        darwinbox_git = _load_darwinbox()
        boards = [
            {"id": str(i), "ats_name": "Darwinbox", "ats_url": f"https://b{i}.darwinbox.in/allJobs", "poll_frequency": "daily"}
            for i in range(2)
        ]
        for statuses, should_raise in [
            (["blocked", "blocked"], True),
            (["blocked", "empty"], False),
            (["blocked", "failed"], True),
        ]:
            saved_scrapes = []

            def fake_save(_db, scrapes, _jobs):
                saved_scrapes.extend(scrapes)
                return 0

            browser = MagicMock()
            buf = io.StringIO()
            with (
                patch.object(darwinbox_git, "fetch_all_rows", return_value=boards),
                patch.object(darwinbox_git, "sync_playwright") as pw,
                patch.object(darwinbox_git, "scrape_site", side_effect=[([], s) for s in statuses]),
                patch.object(darwinbox_git, "save_scrapes_and_jobs", side_effect=fake_save),
                redirect_stdout(buf),
            ):
                pw.return_value.__enter__.return_value.chromium.launch.return_value = browser
                if should_raise:
                    with self.assertRaisesRegex(RuntimeError, "All 2 Darwinbox boards failed or blocked access"):
                        darwinbox_git.run_discovery(MagicMock())
                else:
                    self.assertEqual(darwinbox_git.run_discovery(MagicMock()), 0)
            self.assertEqual(
                [s["status"] for s in saved_scrapes],
                ["failed" if s == "blocked" else s for s in statuses],
            )
            if statuses == ["blocked", "blocked"]:
                self.assertIn("blocked=2, failed=0", buf.getvalue())

    async def test_darwinbox_enrichment_warns_on_all_blocked_but_fails_on_unexpected_error(self):
        darwinbox_git = _load_darwinbox()
        url = "https://acme.darwinbox.in/jobs/1"
        jobs = [{"id": i, "job_url": url} for i in range(4)]
        browser = AsyncMock()
        page = browser.new_context.return_value.new_page.return_value
        page.url = url
        page.wait_for_selector.side_effect = TimeoutError()
        buf = io.StringIO()
        with (
            patch.object(darwinbox_git, "fetch_pending_jobs", return_value=jobs),
            patch.object(
                darwinbox_git,
                "navigate_pending",
                new_callable=AsyncMock,
                side_effect=[MagicMock(status=403), MagicMock(status=401), MagicMock(status=200), MagicMock(status=200)],
            ),
            patch.object(darwinbox_git, "has_closed_heading", return_value=False),
            patch.object(
                darwinbox_git,
                "inspect_page_issue_async",
                side_effect=[("login_redirect", ""), ("not_allowed", "")],
            ),
            patch.object(darwinbox_git, "async_playwright") as pw,
            redirect_stdout(buf),
        ):
            pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
            await darwinbox_git.run_enrichment(MagicMock())
        out = buf.getvalue()
        self.assertIn("http_401=1", out)
        self.assertIn("http_403=1", out)
        self.assertIn("login_redirect=1", out)
        self.assertIn("not_allowed=1", out)

        buf = io.StringIO()
        with (
            patch.object(darwinbox_git, "fetch_pending_jobs", return_value=jobs[:2]),
            patch.object(
                darwinbox_git,
                "navigate_pending",
                new_callable=AsyncMock,
                side_effect=[MagicMock(status=403), ValueError("bug")],
            ),
            patch.object(darwinbox_git, "async_playwright") as pw,
            redirect_stdout(buf),
        ):
            pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
            with self.assertRaisesRegex(RuntimeError, "No descriptions saved"):
                await darwinbox_git.run_enrichment(MagicMock())

    def test_sustain_retries_restricted_boards_and_warns(self):
        sustain = _load_sustain_darwinbox()
        boards = [
            {"id": i, "company_name": name, "jobs_page_url": f"https://{name}.darwinbox.in/allJobs",
             "ats_detected": "darwinbox"}
            for i, name in enumerate(("brigade", "acuity"))
        ]
        for outcome in ("empty", "blocked", "timeout", "broken"):
            browser = MagicMock()
            urls = ["https://brigade.darwinbox.in/ms/candidatev2/error-page/not-allowed", "https://acuity.okta.com/app/login-sso"]
            contexts = []
            for url in urls * 2:
                context = MagicMock()
                page = context.new_page.return_value
                page.url = url
                page.goto.return_value.status = 200
                page.wait_for_function.side_effect = TimeoutError()
                contexts.append(context)
            browser.new_context.side_effect = contexts
            issues = [("not_allowed", ""), ("login_redirect", "")] * 2
            if outcome != "blocked":
                contexts[-1].new_page.return_value.url = boards[-1]["jobs_page_url"]
                if outcome == "empty":
                    issues[-1] = ("empty", "Open Jobs")
                elif outcome == "timeout":
                    issues[-1] = ("timeout", "")
                if outcome == "broken":
                    contexts[-1].new_page.return_value.wait_for_function.side_effect = ValueError("bug")
            with (
                patch.object(sustain, "create_supabase_from_env"),
                patch.object(sustain, "fetch_all_rows", return_value=boards),
                patch.object(sustain, "load_existing_urls", return_value=set()),
                patch.object(sustain, "sync_playwright") as pw,
                patch.object(sustain, "PlaywrightTimeoutError", TimeoutError),
                patch.object(sustain, "inspect_page_issue", side_effect=issues),
                patch.object(sustain.time, "sleep") as sleep,
                redirect_stdout(io.StringIO()) as output,
            ):
                pw.return_value.__enter__.return_value.chromium.launch.return_value = browser
                if outcome in ("timeout", "broken"):
                    with self.assertRaisesRegex(RuntimeError, "Job board visits failed: 1"):
                        sustain.run()
                elif outcome == "blocked":
                    with self.assertRaisesRegex(RuntimeError, "All 2 Darwinbox boards failed or blocked access"):
                        sustain.run()
                    self.assertIn("blocked=2, failed=0", output.getvalue())
                    self.assertIn("::warning::All Darwinbox boards blocked", output.getvalue())
                else:
                    sustain.run()
                    self.assertIn("empty=1, blocked=1, failed=0", output.getvalue())
            sleep.assert_called_once_with(60)
            self.assertEqual(browser.new_context.call_count, 4)
            for context in contexts:
                context.close.assert_called_once()

    def test_sustain_upsert_failure_still_fails_run(self):
        sustain = _load_sustain_darwinbox()
        url = "https://acme.darwinbox.in/allJobs"
        boards = [{"id": 1, "company_name": "Acme", "jobs_page_url": url, "ats_detected": "darwinbox"}]
        page = MagicMock(url=url)
        page.goto.return_value.status = 200
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.first.is_visible.return_value = False
        with (
            patch.object(sustain, "create_supabase_from_env"),
            patch.object(sustain, "fetch_all_rows", return_value=boards),
            patch.object(sustain, "load_existing_urls", return_value=set()),
            patch.object(sustain, "sync_playwright") as pw,
            patch.object(sustain, "_safe_inner", return_value="Sustainability Manager"),
            patch.object(sustain, "_safe_attr", return_value="/jobs/1"),
            patch.object(sustain, "_fetch_details", return_value=(0, 1)),
        ):
            browser = pw.return_value.__enter__.return_value.chromium.launch.return_value
            browser.new_context.return_value.new_page.return_value = page
            with self.assertRaisesRegex(RuntimeError, "1 Darwinbox upserts failed"):
                sustain.run()

    async def test_sustain_darwinbox_defaults_missing_published_date_and_records_scrapes(self):
        from datetime import datetime, timezone

        sustain = _load_sustain_darwinbox()
        url = "https://acme.darwinbox.in/ms/candidatev2/main/careers/jobDetails/1"
        desc_loc = MagicMock()
        desc_loc.count = AsyncMock(return_value=1)
        desc_loc.inner_text = AsyncMock(return_value="Lead solar engineering and ESG reporting. " * 4)
        empty_loc = MagicMock()
        empty_loc.count = AsyncMock(return_value=0)
        empty_loc.first = empty_loc

        def fake_locator(sel):
            if sel in (".jd-container", ".job-summary", ".jd", ".job-description"):
                loc = MagicMock()
                loc.first = desc_loc
                return loc
            return empty_loc

        page = MagicMock(url=url)
        page.goto = AsyncMock(return_value=MagicMock(status=200))
        page.wait_for_selector = AsyncMock()
        page.locator.side_effect = fake_locator
        page.close = AsyncMock()
        browser = MagicMock()
        browser.new_context = AsyncMock(return_value=MagicMock(
            route=AsyncMock(),
            new_page=AsyncMock(return_value=page),
            close=AsyncMock(),
        ))
        browser.close = AsyncMock()
        added = []

        class FakeBatch:
            def __init__(self, *a, **kw):
                pass

            async def add(self, row):
                added.append(row)

            async def finish(self):
                return len(added), 0

        job = {
            "company_sustain_id": 5,
            "title": "Solar Lead",
            "url": url,
            "department": "",
            "location": "",
            "job_type": "",
            "posted": None,
        }
        with (
            patch.object(sustain, "async_playwright") as pw,
            patch.object(sustain, "SustainabilityBatch", FakeBatch),
        ):
            pw.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
            saved, failed = await sustain._fetch_details(MagicMock(), [job])
        self.assertEqual((saved, failed), (1, 0))
        self.assertEqual(added[0]["published_date"], datetime.now(timezone.utc).date().isoformat())

        board_url = "https://acme.darwinbox.in/allJobs"
        boards = [{"id": 5, "company_name": "Acme", "jobs_page_url": board_url, "ats_detected": "darwinbox"}]
        sync_page = MagicMock(url=board_url)
        sync_page.goto.return_value.status = 200
        sync_page.locator.return_value.count.return_value = 0
        sync_page.wait_for_function.side_effect = TimeoutError()
        sync_browser = MagicMock()
        sync_browser.new_context.return_value.new_page.return_value = sync_page
        with (
            patch.object(sustain, "create_supabase_from_env"),
            patch.object(sustain, "fetch_all_rows", return_value=boards),
            patch.object(sustain, "load_existing_urls", return_value=set()),
            patch.object(sustain, "sync_playwright") as sync_pw,
            patch.object(sustain, "PlaywrightTimeoutError", TimeoutError),
            patch.object(sustain, "inspect_page_issue", return_value=("empty", "Careers")),
            patch.object(sustain, "record_sustain_scrapes", return_value=(1, 0)) as telemetry,
            redirect_stdout(io.StringIO()),
        ):
            sync_pw.return_value.__enter__.return_value.chromium.launch.return_value = sync_browser
            sustain.run()
        telemetry.assert_called_once()
        obs = telemetry.call_args.args[1]
        self.assertEqual([(o["url"], o["status"]) for o in obs], [(board_url, "empty")])
