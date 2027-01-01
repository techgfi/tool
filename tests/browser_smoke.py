"""Run separately with Playwright Chromium installed. All HTTP responses are local fixtures."""

import os
import csv
import tempfile
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from level3 import level3
from level4.pipeline import open_pending_job
from scraper_utils import PageGone
from enrichment_report import build_report_html


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_outreach_directory_honors_job_identity_filters_and_recipient_checks(self):
        job = {
            "source_table": "jobs", "job_title": "Grid Engineer", "company_name": "NorthGrid",
            "employee_count": 8, "domain": "northgrid.io", "target_role": "founder",
            "primary_name": "Maya Sen", "primary_title": "Co-Founder", "primary_email": "maya@northgrid.io",
            "primary_email_type": "founder_or_exec", "primary_email_verified": "verified",
            "match_status": "matched", "source_provider": "apollo", "restricted": False,
            "match_evidence": "Founder </script><img src=x onerror=alert(1)>",
        }
        rows = [{**job, "job_id": i} for i in range(1, 56)]
        rows.extend([
            {**job, "job_id": 1, "source_table": "jobs_sustain", "job_title": "  =formula()",
             "primary_email": "liz@northgrid.io", "primary_email_verified": "mx_valid"},
            {**job, "job_id": 56, "primary_email": "sue@northgrid.io", "restricted": True},
        ])
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
            try:
                page = await browser.new_page()
                page.set_default_timeout(3000)
                requests, errors = [], []
                page.on("request", lambda request: requests.append(request.url))
                page.on("pageerror", lambda error: errors.append(str(error)))
                await page.set_content(build_report_html(rows))
                self.assertEqual(await page.locator("tr.listing").count(), 50)
                await page.locator("#next").click()
                self.assertEqual(await page.locator("tr.listing").count(), 7)
                await page.locator('[data-queue="verified"]').click()
                await page.locator("tr.listing").first.click()
                self.assertEqual(await page.locator(".detail").count(), 1)
                self.assertIn("Founder </script>", await page.locator(".detail").inner_text())
                await page.get_by_role("button", name="Draft email").click()
                self.assertIn("Grid Engineer", await page.locator("#subject").input_value())
                self.assertTrue((await page.locator("#mailto").get_attribute("href")).startswith("mailto:maya@"))
                await page.keyboard.press("Escape")
                with tempfile.TemporaryDirectory() as folder:
                    async def export():
                        async with page.expect_download() as download:
                            await page.locator("#export").click()
                        path = Path(folder) / "filtered.csv"
                        await (await download.value).save_as(path)
                        with path.open(encoding="utf-8-sig", newline="") as f:
                            return list(csv.DictReader(f))

                    self.assertEqual(len(await export()), 55)
                    await page.locator('[data-queue="check_mailbox"]').click()
                    self.assertTrue((await export())[0]["job_title"].startswith("'="))
                await page.locator('[data-queue="check_mailbox"]').click()
                await page.locator("tr.listing").first.click()
                self.assertEqual(await page.get_by_role("button", name="Draft email").count(), 1)
                await page.locator('[data-queue="restricted"]').click()
                await page.locator("tr.listing").first.click()
                self.assertEqual(await page.get_by_role("button", name="Draft email").count(), 0)
                await page.locator("#reset").click()
                await page.locator("#search").fill("jobs_sustain/1")
                self.assertEqual(await page.locator("tr.listing").count(), 1)
                await page.set_viewport_size({"width": 375, "height": 825})
                self.assertTrue(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                self.assertEqual(errors, [])
                self.assertEqual(requests, [])
            finally:
                await browser.close()

    async def test_failed_navigation_cannot_supply_the_recovered_ats(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                executable_path=os.getenv("CHROMIUM_PATH")
            )
            try:
                page = await browser.new_page()
                url = "https://acme.example/careers"
                attempts = iter(
                    [
                        (
                            404,
                            '<script src="https://boards.greenhouse.io/embed/job_board/js?for=oldtenant"></script>',
                        ),
                        (200, '<a href="https://jobs.lever.co/acme">Apply</a>'),
                    ]
                )

                async def serve(route):
                    if route.request.url == url:
                        status, body = next(attempts)
                        await route.fulfill(
                            status=status, content_type="text/html", body=body
                        )
                    else:
                        await route.fulfill(
                            content_type="application/javascript", body=""
                        )

                await page.route("**/*", serve)
                with patch.object(level3, "SETTLE_MS", 0):
                    self.assertEqual(
                        await level3.scrape_page(page, url),
                        ("Lever", "https://jobs.lever.co/acme"),
                    )
            finally:
                await browser.close()

    async def test_http_error_and_recovered_board(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                executable_path=os.getenv("CHROMIUM_PATH")
            )
            try:
                page = await browser.new_page()
                url = "https://jobs.acme.example/openings"
                html = '<a href="https://jobs.lever.co/acme">Apply</a>'
                for status, expected in [
                    (503, ("Error", None)),
                    (200, ("Lever", "https://jobs.lever.co/acme")),
                ]:
                    with self.subTest(status=status):
                        await page.route(
                            "**/*",
                            lambda route: route.fulfill(
                                status=status, content_type="text/html", body=html
                            ),
                        )
                        with patch.object(level3, "SETTLE_MS", 0):
                            self.assertEqual(
                                await level3.scrape_page(page, url), expected
                            )
                        await page.unroute("**/*")
                await page.route(
                    "**/*",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body="<h1>Wind Analyst</h1><h2 hidden>Job closed</h2>",
                    ),
                )
                await open_pending_job(page, url, timeout=5000)
                await page.unroute("**/*")
                await page.route(
                    "**/*",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body="<h1>This position has been filled.</h1>",
                    ),
                )
                with self.assertRaises(PageGone):
                    await open_pending_job(page, url, timeout=5000)
                await page.unroute("**/*")
                await page.route(
                    "**/*",
                    lambda route: route.fulfill(
                        status=200, content_type="text/html",
                        body='<div class="sorry-block"><h2>Sorry,</h2>'
                             '<h4>This job posting is no longer available.</h4></div>',
                    ),
                )
                with self.assertRaises(PageGone):
                    await open_pending_job(page, url, timeout=5000)
            finally:
                await browser.close()


if __name__ == "__main__":
    unittest.main()
