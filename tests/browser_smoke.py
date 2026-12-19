"""Run separately with Playwright Chromium installed. All HTTP responses are local fixtures."""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from level3 import level3
from level4.pipeline import open_pending_job
from scraper_utils import PageGone


class BrowserTests(unittest.IsolatedAsyncioTestCase):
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
            finally:
                await browser.close()


if __name__ == "__main__":
    unittest.main()
