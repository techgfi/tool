"""Offline discovery fixtures. No employer requests or database credentials."""

import asyncio
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]


def load_script(path):
    spec = spec_from_file_location("discovery_fixture", ROOT / path)
    module = module_from_spec(spec)
    with (
        patch.dict(
            sys.modules,
            {
                name: MagicMock()
                for name in (
                    "scrapling",
                    "scrapling.fetchers",
                    "playwright",
                    "playwright.async_api",
                )
            },
        ),
        patch("dotenv.load_dotenv"),
    ):
        spec.loader.exec_module(module)
    return module


def response(url, *links, status=200):
    page = MagicMock(url=url, status=status)
    page.css.return_value = [
        MagicMock(text="Careers", attrib={"href": link}) for link in links
    ]
    page.get_all_text.return_value = "Welcome"
    return page


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_company_subdomain_but_not_unrelated_hosts(self):
        mod = load_script("level1&2/level1&2.py")
        root = "https://www.acme.example"
        jobs = "https://jobs.acme.example/openings"
        pages = {
            root: response(
                root,
                "https://fakeacme.example/jobs",
                "https://acme.example.org/jobs",
                jobs,
            ),
            jobs: response(jobs, "https://jobs.lever.co/acme"),
        }
        with patch.object(mod, "fetch_static", side_effect=pages.get) as fetch:
            result = await mod.find_job_page_for_domain(root)
        self.assertEqual(result["job_url"], jobs)
        visited = {c.args[0] for c in fetch.await_args_list}
        self.assertNotIn("https://fakeacme.example/jobs", visited)
        self.assertNotIn("https://acme.example.org/jobs", visited)

    async def test_unavailable_homepage_remains_pending(self):
        mod = load_script("level1&2/level1&2.py")
        db = MagicMock()
        row = {"id": 1, "name": "Acme", "domain": "acme.example"}
        with (
            patch.object(mod, "create_supabase_from_env", return_value=db),
            patch.object(mod, "fetch_all_rows", side_effect=[[row], []]),
            patch.object(
                mod,
                "fetch_static",
                return_value=response("https://acme.example", status=503),
            ),
        ):
            with self.assertRaises(RuntimeError):
                await mod.process_supabase_companies()
        db.table.assert_not_called()

    async def test_inflight_duplicate_is_not_a_committed_company(self):
        mod = load_script("level1&2/level1&2.py")
        db = MagicMock()
        rows = [{"id": i, "name": "Acme", "domain": "acme.example"} for i in (1, 2)]

        async def unavailable(url):
            await asyncio.sleep(0)
            raise TimeoutError()

        with (
            patch.object(mod, "create_supabase_from_env", return_value=db),
            patch.object(mod, "fetch_all_rows", side_effect=[rows, []]),
            patch.object(
                mod, "verify_homepage_url", return_value="https://acme.example"
            ),
            patch.object(mod, "find_job_page_for_domain", side_effect=unavailable),
        ):
            with self.assertRaisesRegex(RuntimeError, "inconclusive"):
                await mod.process_supabase_companies()
        db.table.assert_not_called()

    async def test_failed_navigation_is_not_a_negative_ats_match(self):
        mod = load_script("level3/level3.py")
        url = "https://acme.example/careers"
        for status in (403, 429, 503, None, 200):
            with self.subTest(status=status):
                result = None if status is None else MagicMock(status=status)
                page = MagicMock(
                    url=url,
                    goto=AsyncMock(return_value=result),
                    wait_for_timeout=AsyncMock(),
                    content=AsyncMock(return_value=""),
                )
                self.assertEqual(
                    await mod.scrape_page(page, url),
                    ("Unknown" if status == 200 else "Error", None),
                )
                page.remove_listener.assert_called_once()

    async def test_embedded_board_reaches_level_three(self):
        mod = load_script("level1&2/level1&2.py")
        root = "https://acme.example"
        careers = root + "/careers"
        for tag, src in (
            ("script", "https://boards.greenhouse.io/embed/job_board/js?for=acme"),
            ("iframe", "https://jobs.lever.co/acme"),
        ):
            page = response(careers)
            page.css.side_effect = lambda query: (
                [MagicMock(attrib={"src": src})] if tag + "[src]" in query else []
            )
            with patch.object(mod, "fetch_static", return_value=page):
                result = await mod.find_job_page_for_domain(root)
            self.assertEqual(result["job_url"], careers)
            self.assertIn("acme", mod.match_ats(src)[1])

    async def test_external_provider_link_is_evidence_without_crawling_it(self):
        mod = load_script("level1&2/level1&2.py")
        root = "https://acme.example"
        for link in (
            "https://ats.rippling.com/acme/jobs",
            "https://acme.taleo.net/careersection/2/jobsearch.ftl",
            "https://career.successfactors.com/career?company=acme",
        ):
            pages = {root: response(root, link)}
            with patch.object(mod, "fetch_static", side_effect=pages.get) as fetch:
                result = await mod.find_job_page_for_domain(root)
            self.assertEqual(result["job_url"], root)
            self.assertTrue(mod.match_ats(link)[0])
            self.assertNotIn(link, [c.args[0] for c in fetch.await_args_list])
