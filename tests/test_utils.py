from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from location_utils import (
    clean_location,
    clean_utm_url,
    is_india_location,
    standardize_location,
)
from publishing import (
    MODELS,
    Enrichment,
    enforce_structural_rules,
    plain_word_count,
)
from scraper_utils import (
    extract_jsonld_jobposting,
    fetch_all_rows,
    is_sustainability_title,
    normalize_job_type,
    parse_experience_range,
    parse_posted_date,
    safe_url,
)


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PublishingFixTests(unittest.TestCase):
    def test_enforce_structural_rules_keeps_parens_and_drops_placeholders(self):
        raw = (
            "ROLE:\n"
            "- Lead ESG reporting (BRSR & CSRD) across 3 plants\n"
            "- Ensure nonetheless all metrics are audited\n"
            "- No specific experience required\n"
            "- No benefits are capped; unlimited PTO\n"
            "- None\n"
            "REQUIREMENTS:\n"
            "- Bachelor's degree (B.Tech/BE)\n"
            "- N/A\n"
            "BENEFITS:\n"
            "- Not mentioned\n"
        )
        out = enforce_structural_rules(raw)
        self.assertIn("Lead ESG reporting (BRSR & CSRD) across 3 plants", out)
        self.assertIn("Ensure nonetheless all metrics are audited", out)
        self.assertIn("No specific experience required", out)
        self.assertIn("No benefits are capped; unlimited PTO", out)
        self.assertIn("Bachelor's degree (B.Tech/BE)", out)
        self.assertNotIn("- None", out)
        self.assertNotIn("- N/A", out)
        self.assertNotIn("BENEFITS", out)

    def test_plain_word_count_ignores_html_markup(self):
        html = "<div>" + " ".join('<span class="word-wrap-item">hi</span>' for _ in range(30)) + "</div>"
        self.assertEqual(plain_word_count(html), 30)
        self.assertGreater(len(html.split()), 50)

    def test_fallback_model_is_active_and_404_skips_model(self):
        self.assertIn("qwen/qwen3.8-27b", MODELS)
        with patch.dict("os.environ", {"API_KEY1": "k"}, clear=True), patch("publishing.Groq") as groq:
            err = Exception("gone")
            err.status_code = 404
            reply = MagicMock()
            reply.choices[0].message.content = "ok"
            groq.return_value.chat.completions.create.side_effect = [err, reply]
            svc = Enrichment()
            self.assertEqual(svc.complete("hi"), "ok")
            self.assertEqual(svc.cooldown[svc.clients[0], MODELS[0]], float("inf"))


class LocationFixTests(unittest.TestCase):
    def test_foreign_remote_and_ambiguous_locations_rejected(self):
        for loc in (
            "Remote, Madrid",
            "Remote (EU)",
            "Remote, Riyadh",
            "Remote, Kuala Lumpur",
            "Hyderabad, Pakistan",
            "Delhi, Ontario, Canada",
            "Salt Lake, Utah",
            "Salem, Oregon",
            "Agra, Kansas",
            "new york, u.s.",
            "u.s.a.",
            "Indianapolis, Indiana",
            "Anywhere",
        ):
            self.assertFalse(is_india_location(loc), msg=f"Should reject {loc}")

    def test_india_and_bare_remote_accepted(self):
        for loc in (
            "Remote",
            "Remote (Hybrid)",
            "Remote (IST)",
            "Remote, India",
            "Bengaluru",
            "Bengaluru (APAC)",
            "Mumbai, EMEA",
            "Global Hub, Pune",
            "Hyderabad, US Shift",
            "Chennai, UK Client",
            "Bhubaneswar, Odisha",
            "50 MW Solar Site, Jaipur, Rajasthan",
            "Mumbai (Hybrid)",
        ):
            self.assertTrue(is_india_location(loc), msg=f"Should accept {loc}")

    def test_standardize_location_edge_cases(self):
        self.assertEqual(standardize_location("Goa"), "Goa, India")
        self.assertEqual(standardize_location("Remote, Mumbai"), "Remote, Mumbai, Maharashtra, India")
        self.assertEqual(standardize_location("Remote, Madrid"), "Remote, Madrid")
        self.assertEqual(standardize_location("Hyderabad, Pakistan"), "Hyderabad, Pakistan")
        self.assertEqual(standardize_location("Salt Lake, Utah"), "Salt Lake, Utah")
        self.assertIn("Jaipur", clean_location("50 MW Solar Site, Jaipur, Rajasthan"))

    def test_is_india_fails_closed_on_llm_outage(self):
        self.assertFalse(is_india_location("SomeUnknownTown", llm_complete=lambda *a, **kw: None))

    def test_clean_utm_url_idempotent_and_pixxel_case_insensitive(self):
        once = clean_utm_url("https://jobs.example.com/123?foo=1")
        twice = clean_utm_url(once)
        self.assertEqual(once, twice)
        self.assertEqual(
            clean_utm_url("https://PIXXEL.DARWINBOX.IN/jobs/1?utm_source=x"),
            "https://PIXXEL.DARWINBOX.IN/jobs/1",
        )


class ScraperUtilsTests(unittest.TestCase):
    def test_parse_posted_date(self):
        now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(parse_posted_date("Posted Today", now=now), "2026-12-18")
        self.assertEqual(parse_posted_date("2 weeks ago", now=now), "2026-12-04")
        self.assertEqual(parse_posted_date("3 months ago", now=now), "2026-09-19")
        self.assertEqual(parse_posted_date("2026-12-01T10:00:00Z", now=now), "2026-12-01")
        self.assertEqual(parse_posted_date("05/06/2026", prefer_day_first=True, now=now), "2026-06-05")
        self.assertEqual(parse_posted_date("05/06/2026", prefer_day_first=False, now=now), "2026-05-06")
        self.assertEqual(parse_posted_date("Closing today, posted 10 days ago", now=now), "2026-12-08")
        self.assertEqual(parse_posted_date("5+ days ago", now=now), "2026-12-13")

    def test_parse_experience_range(self):
        self.assertEqual(parse_experience_range("1.5 - 3 years"), (1, 3))
        self.assertEqual(parse_experience_range("Up to 3 years"), (0, 3))
        self.assertEqual(parse_experience_range("6 months"), (0, 0))
        self.assertEqual(parse_experience_range("6 months to 2 years"), (0, 2))
        self.assertEqual(parse_experience_range("Min 3 - Max 7 years"), (3, 7))
        self.assertEqual(parse_experience_range("2026 batch"), (None, None))
        self.assertEqual(parse_experience_range("5+ years"), (5, None))
        self.assertEqual(parse_experience_range("3+"), (3, None))
        self.assertEqual(parse_experience_range("Entry level - 2 years"), (0, 2))

    def test_normalize_job_type(self):
        self.assertEqual(normalize_job_type("Partner"), None)
        self.assertEqual(normalize_job_type("Department Head"), None)
        self.assertEqual(normalize_job_type("Training Manager"), None)
        self.assertEqual(normalize_job_type("Part-time"), "Contractor")
        self.assertEqual(normalize_job_type("Full Time"), "Full Time")
        self.assertEqual(normalize_job_type("Summer Internship"), "Internship")

    def test_safe_url(self):
        self.assertIsNone(safe_url("https://acme.freshteam.com/jobs", "NA"))
        self.assertIsNone(safe_url("https://acme.freshteam.com/jobs", "javascript:void(0)"))
        self.assertEqual(safe_url("https://acme.freshteam.com/jobs", "/jobs/42"), "https://acme.freshteam.com/jobs/42")

    def test_jsonld_handles_graph_and_list_type(self):
        html = (
            '<script type="application/ld+json">'
            '{"@graph":[{"@type":["Thing","JobPosting"],"datePosted":"2026-12-01","description":"<p>Hi</p>"}]}'
            "</script>"
        )
        posting = extract_jsonld_jobposting(html)
        self.assertIsNotNone(posting)
        self.assertEqual(posting["datePosted"], "2026-12-01")

    def test_sustainability_title_precision(self):
        for title in (
            "CSRD Reporting Lead",
            "BRSR Manager",
            "Scope 3 Analyst",
            "Green Hydrogen Engineer",
            "EV Charging Lead",
            "Energy Transition Lead",
            "Environmental, Social and Governance Lead",
            "Environment, Health & Safety Lead",
            "Hazardous Waste Manager",
            "CDP Reporting Analyst",
            "GIS Analyst",
            "HSSE Manager",
        ):
            self.assertTrue(is_sustainability_title(title), msg=f"Should match {title}")
        for title in ("KYC Compliance Manager", "Cyber Resilience Lead", "Linux Environment Admin", "Food Safety Officer"):
            self.assertFalse(is_sustainability_title(title), msg=f"Should reject {title}")

    def test_fetch_all_rows_paginates(self):
        class FakeQuery:
            def __init__(self, data):
                self.data = data

            def range(self, start, end):
                self.slice = self.data[start : end + 1]
                return self

            def execute(self):
                return MagicMock(data=self.slice)

        dataset = [{"id": i} for i in range(2500)]
        rows = fetch_all_rows(lambda: FakeQuery(dataset), page_size=1000)
        self.assertEqual(len(rows), 2500)


class DiscoveryAndAtsTests(unittest.TestCase):
    def test_level12_timeout_and_origin(self):
        with patch.dict(sys.modules, {"scrapling": MagicMock(), "scrapling.fetchers": MagicMock()}):
            mod = _load_module("level12_mod", "level1&2/level1&2.py")
        self.assertEqual(mod.REQUEST_TIMEOUT_SECONDS, 20)
        self.assertEqual(mod.normalize_origin("https://www.Acme.com/en/home?utm=1"), "https://www.acme.com")

        empty_page = MagicMock()
        empty_page.get_all_text.return_value = "404 Not Found"
        empty_page.css.return_value = []
        conf, _ = mod.evaluate_as_jobs_page(empty_page, "https://acme.com/careers")
        self.assertLess(conf, 0.7)

    def test_level3_match_ats_fixes(self):
        with patch.dict(
            sys.modules,
            {"playwright": MagicMock(), "playwright.async_api": MagicMock()},
        ):
            mod = _load_module("level3_mod", "level3/level3.py")

        self.assertEqual(
            mod.match_ats("https://wd3.myworkdaysite.com/recruiting/acme/Careers/job/123"),
            ("Workday", "https://wd3.myworkdaysite.com/recruiting/acme/Careers"),
        )
        self.assertEqual(
            mod.match_ats("https://acme.wd3.myworkdayjobs.com/Careers/job/123"),
            ("Workday", "https://acme.wd3.myworkdayjobs.com/Careers"),
        )
        self.assertEqual(
            mod.match_ats("https://wd5.myworkdaysite.com/en-US/recruiting/acme/Careers/job/123"),
            ("Workday", "https://wd5.myworkdaysite.com/en-US/recruiting/acme/Careers"),
        )
        self.assertEqual(
            mod.match_ats("https://acme.taleo.net/careersection/jobdetail.ftl?job=123"),
            ("Taleo", "https://acme.taleo.net/careersection/2/jobsearch.ftl"),
        )
        self.assertEqual(
            mod.match_ats("https://jobs.eu.lever.co/acme/123"),
            ("Lever", "https://jobs.eu.lever.co/acme"),
        )
        self.assertEqual(
            mod.match_ats("https://boards.greenhouse.io/embed/job_board/js?for=acme"),
            ("Greenhouse", "https://boards.greenhouse.io/acme"),
        )
        self.assertEqual(
            mod.match_ats("https://boards.eu.greenhouse.io/acme"),
            ("Greenhouse", "https://boards.eu.greenhouse.io/acme"),
        )
        self.assertEqual(
            mod.match_ats("https://acme.eightfold.ai/careers?pid=123"),
            ("Eightfold", "https://acme.eightfold.ai/careers"),
        )
        self.assertEqual(
            mod.match_ats("https://fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs"),
            ("Oracle Cloud", "https://fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs"),
        )
        self.assertEqual(mod.match_ats("https://www.keka.com/hr-software"), (None, None))
        self.assertEqual(mod.match_ats("https://www.rippling.com/blog/hiring"), (None, None))
        self.assertEqual(mod.match_ats("https://www.rippling.com/careers/open-roles"), (None, None))
        self.assertEqual(mod.match_ats("https://recruitcrm.io/apply/"), (None, None))
        self.assertEqual(mod.match_ats("https://recruitcrm.io/apply/123456"), ("RecruitCRM", "https://recruitcrm.io/apply/123456"))


if __name__ == "__main__":
    unittest.main()
