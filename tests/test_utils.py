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
    calculate_experience_string,
    clean_location,
    clean_utm_url,
    extract_experience_from_description,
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
    extract_jsonld_metadata,
    fetch_all_rows,
    html_to_text,
    is_sustainability_title,
    normalize_job_type,
    parse_experience_range,
    parse_posted_date,
    safe_url,
    upsert_jobs_batched,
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
            reply.choices[0].finish_reason = "stop"
            reply.choices[0].message.content = "ok"
            groq.return_value.chat.completions.create.side_effect = [err, reply]
            svc = Enrichment()
            self.assertEqual(svc.complete("hi"), "ok")
            self.assertEqual(svc.cooldown[svc.clients[0], MODELS[0]], float("inf"))

    def test_qwen_model_receives_reasoning_effort_none(self):
        with patch.dict("os.environ", {"API_KEY1": "k"}, clear=True), patch("publishing.Groq") as groq:
            err = Exception("gone")
            err.status_code = 404
            reply = MagicMock()
            reply.choices[0].finish_reason = "stop"
            reply.choices[0].message.content = "ok"
            create = groq.return_value.chat.completions.create
            create.side_effect = [err, reply]
            svc = Enrichment()
            self.assertEqual(svc.complete("hi"), "ok")
            first_kwargs = create.call_args_list[0].kwargs
            second_kwargs = create.call_args_list[1].kwargs
            self.assertEqual(first_kwargs.get("reasoning_effort"), "low")
            self.assertEqual(second_kwargs.get("reasoning_effort"), "none")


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
            "Outside India",
            "Remote (Not India)",
            "Non-India",
            "Delhi, US.",
            "Hyderabad, US.",
            "Salem, OR",
            "Delhi, ON",
            "Delhi, NY",
            "Salt Lake, UT",
            "Remote",
            "Remote (Hybrid)",
            "Remote (IST)",
            "Bengaluru, UK",
            "Bengaluru, US.",
            "Mumbai, Singapore",
            "Pune | Berlin",
        ):
            self.assertFalse(is_india_location(loc), msg=f"Should reject {loc}")

    def test_india_and_bare_remote_accepted(self):
        for loc in (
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
            "Mumbai (Not Remote)",
            "Mumbai, Non-Remote",
            "Delhi-NCR",
            "Remote-Mumbai",
            "Mumbai-Maharashtra",
        ):
            self.assertTrue(is_india_location(loc), msg=f"Should accept {loc}")

    def test_standardize_location_edge_cases(self):
        self.assertEqual(standardize_location("Goa"), "Goa, India")
        self.assertEqual(standardize_location("Remote, Mumbai"), "Remote, Mumbai, Maharashtra, India")
        self.assertEqual(standardize_location("Remote-Mumbai"), "Remote, Mumbai, Maharashtra, India")
        self.assertEqual(standardize_location("Delhi-NCR"), "Delhi NCR, Delhi, India")
        self.assertEqual(standardize_location("Mumbai-Maharashtra"), "Mumbai, Maharashtra, India")
        self.assertEqual(standardize_location("Mumbai (Not Remote)"), "Mumbai, Maharashtra, India")
        self.assertEqual(standardize_location("Mumbai, Non-Remote"), "Mumbai, Maharashtra, India")
        self.assertEqual(standardize_location("Not Remote"), "Not Remote")
        self.assertEqual(standardize_location("Remote, Madrid"), "Remote, Madrid")
        self.assertEqual(standardize_location("Hyderabad, Pakistan"), "Hyderabad, Pakistan")
        self.assertEqual(standardize_location("Salt Lake, Utah"), "Salt Lake, Utah")
        self.assertIn("Jaipur", clean_location("50 MW Solar Site, Jaipur, Rajasthan"))

    def test_standardize_location_llm_cache_and_fallback(self):
        cache = {}
        self.assertEqual(
            standardize_location("Unmapped Place", llm_complete=lambda *_: None, cache=cache, fallback_to_title=False),
            "",
        )
        self.assertEqual(cache, {})
        self.assertEqual(
            standardize_location(
                "Unmapped Place",
                llm_complete=lambda *_: "Mysore, Karnataka, India\nExtra note",
                cache=cache,
                fallback_to_title=False,
            ),
            "Mysore, Karnataka, India",
        )
        self.assertEqual(cache["unmapped place"], "Mysore, Karnataka, India")
        self.assertEqual(
            standardize_location("Unmapped Place", llm_complete=lambda *_: None, cache=cache, fallback_to_title=False),
            "Mysore, Karnataka, India",
        )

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

    def test_calculate_experience_string_and_html_extractor(self):
        self.assertEqual(calculate_experience_string(0, 0), "0 years")
        self.assertIsNone(calculate_experience_string(None, None))
        self.assertIsNone(calculate_experience_string(0, None))
        self.assertIsNone(calculate_experience_string(None, 0))
        self.assertEqual(calculate_experience_string(0, 2), "0-2 years")
        self.assertEqual(calculate_experience_string(3, None), "3+ years")
        self.assertEqual(calculate_experience_string(3, 5), "3-5 years")
        self.assertEqual(
            extract_experience_from_description("<p>Established 100 years ago.</p><ul><li>Minimum 5 years of solar engineering experience</li></ul>"),
            (5, None),
        )
        self.assertEqual(
            extract_experience_from_description("20 years in the industry serving global clients"),
            (None, None),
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
        self.assertEqual(parse_posted_date("30 + days ago", now=now), "2026-11-18")
        self.assertEqual(parse_posted_date("2 months+ ago", now=now), "2026-10-19")
        self.assertEqual(parse_posted_date("99999999 days ago", now=now), None)
        self.assertEqual(parse_posted_date("2026-12-01.", now=now), "2026-12-01")
        self.assertEqual(parse_posted_date("2026-12-01, Mumbai", now=now), "2026-12-01")
        self.assertEqual(parse_posted_date("2026-12-01Z", now=now), "2026-12-01")
        self.assertEqual(parse_posted_date("(2026-12-01)", now=now), "2026-12-01")
        self.assertEqual(parse_posted_date("Posted on 2026-12-01.", now=now), "2026-12-01")
        self.assertEqual(parse_posted_date("2026-12-01-123", now=now), None)
        self.assertEqual(parse_posted_date("05-06-26", prefer_day_first=True, now=now), "2026-06-05")

    def test_parse_experience_range(self):
        self.assertEqual(parse_experience_range("1.5 - 3 years"), (1, 3))
        self.assertEqual(parse_experience_range("Up to 3 years"), (0, 3))
        self.assertEqual(parse_experience_range("No more than 3 years"), (0, 3))
        self.assertEqual(parse_experience_range("1 year or less"), (0, 1))
        self.assertEqual(parse_experience_range("6 months"), (0, 0))
        self.assertEqual(parse_experience_range("18 months"), (1, 1))
        self.assertEqual(parse_experience_range("18-24 months of experience"), (1, 2))
        self.assertEqual(parse_experience_range("12+ months"), (1, None))
        self.assertEqual(parse_experience_range("3 toto 6 months"), (0, 0))
        self.assertEqual(parse_experience_range("6 months to 2 years"), (0, 2))
        self.assertEqual(parse_experience_range("Min 3 - Max 7 years"), (3, 7))
        self.assertEqual(parse_experience_range("Min 3 years - Max 7 years"), (3, 7))
        self.assertEqual(parse_experience_range("5 years - 8 years"), (5, 8))
        self.assertEqual(parse_experience_range("5-2 years"), (None, None))
        self.assertEqual(parse_experience_range("2to4 years"), (2, 4))
        self.assertEqual(parse_experience_range("3-5"), (3, 5))
        self.assertEqual(parse_experience_range("15 - 25 LPA"), (None, None))
        self.assertEqual(parse_experience_range("Max 10 LPA"), (None, None))
        self.assertEqual(parse_experience_range("2026-05-10"), (None, None))
        self.assertEqual(parse_experience_range("Job ID 12-34"), (None, None))
        self.assertEqual(parse_experience_range("2026 batch"), (None, None))
        self.assertEqual(parse_experience_range("5+ years"), (5, None))
        self.assertEqual(parse_experience_range("3+"), (3, None))
        self.assertEqual(parse_experience_range("Entry level - 2 years"), (0, 2))

    def test_normalize_job_type(self):
        for label in ("Contractual", "Training", "Fixed Term Employment", "fixed-term", "FIXED_TERM_CONTRACT"):
            self.assertEqual(normalize_job_type(label), "Contractor", label)
        self.assertEqual(normalize_job_type("Partner"), None)
        self.assertEqual(normalize_job_type("Department Head"), None)
        self.assertEqual(normalize_job_type("Training Manager"), None)
        self.assertEqual(normalize_job_type("Part-time"), "Contractor")
        self.assertEqual(normalize_job_type("PART_TIME"), "Contractor")
        self.assertEqual(normalize_job_type("CONTRACT_TO_HIRE"), "Contractor")
        self.assertEqual(normalize_job_type("SUMMER_INTERN"), "Internship")
        self.assertEqual(normalize_job_type("FULL_TIME"), "Full Time")
        self.assertEqual(normalize_job_type("Full Time"), "Full Time")
        self.assertEqual(normalize_job_type("Summer Internship"), "Internship")

    def test_html_to_text_separates_table_cells_and_inline_tags(self):
        text = html_to_text("<table><tr><th>City</th><td>Mumbai</td></tr></table><span>Alpha</span><span>Beta</span>")
        self.assertIn("City\nMumbai", text)
        self.assertIn("Alpha Beta", text)

    def test_upsert_jobs_batched_reraises_non_data_errors_and_counts_ignored_dupes(self):
        class ServerBoom(Exception):
            code = "500"

        calls = []

        class FakeSupabase:
            def __init__(self, exc=None, return_data=None):
                self.exc = exc
                self.return_data = return_data

            def table(self, _):
                return self

            def upsert(self, batch, **_):
                calls.append(len(batch))
                return self

            def execute(self):
                if self.exc:
                    raise self.exc
                return MagicMock(data=self.return_data)

        jobs = [{"job_url": f"https://example.com/{i}"} for i in range(3)]
        with patch("scraper_utils.time.sleep"):
            with self.assertRaises(ServerBoom):
                upsert_jobs_batched(FakeSupabase(exc=ServerBoom("down")), "jobs", jobs, batch_size=50)
        self.assertEqual(calls, [3, 3, 3, 3])  # retried batch once, never split into 3 single-row storms

        saved, failed = upsert_jobs_batched(
            FakeSupabase(return_data=[jobs[0]]),
            "jobs",
            jobs,
            batch_size=50,
            ignore_duplicates=True,
        )
        self.assertEqual((saved, failed), (1, 0))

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

    def test_extract_jsonld_metadata(self):
        meta = extract_jsonld_metadata(
            {
                "validThrough": "2027-02-15T23:59:59Z",
                "hiringOrganization": {
                    "name": "SolarCo GmbH",
                    "sameAs": ["not-a-url", "https://solarco.example/about"],
                },
                "baseSalary": {
                    "currency": "EUR",
                    "value": {"minValue": 60000, "maxValue": 80000, "unitText": "YEAR"},
                },
                "industry": ["Renewable Energy", "Utilities"],
            }
        )
        self.assertEqual(meta["valid_through"], "2027-02-15")
        self.assertEqual(meta["hiring_organization"], "SolarCo GmbH")
        self.assertEqual(meta["company_website"], "https://solarco.example/about")
        self.assertEqual(meta["salary"], "EUR 60000-80000 YEAR")
        self.assertEqual(meta["industry"], "Renewable Energy")
        self.assertEqual(extract_jsonld_metadata(None)["valid_through"], None)

    def test_sustainability_title_precision(self):
        for title in (
            "Environmental Educator",
            "Environmental Economist",
            "Environmental Researcher",
            "Environmental Attorney",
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
            "Green Bonds Analyst",
            "Green Buildings Lead",
            "Battery Cells Engineer",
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
        self.assertEqual(
            mod.match_ats("https://acme.darwinbox.com/ms/candidatev2/main/careers/allJobs"),
            ("Darwinbox", "https://acme.darwinbox.com/ms/candidatev2/main/careers/allJobs"),
        )
        self.assertEqual(
            mod.match_ats("https://acme.darwinbox.in/jobs/1"),
            ("Darwinbox", "https://acme.darwinbox.in/ms/candidatev2/main/careers/allJobs"),
        )
        self.assertEqual(mod.match_ats("https://www.darwinbox.com/careers"), (None, None))
        self.assertEqual(
            mod.match_ats("https://jobs.workable.com/acme"),
            ("Workable", "https://apply.workable.com/acme/"),
        )
        self.assertEqual(mod.match_ats("https://jobs.workable.com/careers"), (None, None))
        self.assertEqual(mod.match_ats("https://recruitcrm.io/apply/"), (None, None))
        self.assertEqual(mod.match_ats("https://recruitcrm.io/apply/123456"), ("RecruitCRM", "https://recruitcrm.io/apply/123456"))
        for bad_wd in (
            "https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/External/jobs",
            "https://acme.wd3.myworkdayjobs.com/en-US/wday/cxs/acme/External/jobs",
            "https://acme.wd3.myworkdayjobs.com/assets/foo.js",
            "https://acme.wd3.myworkdayjobs.com/en-US/job/Bangalore/Eng_R1",
            "https://acme.wd3.myworkdayjobs.com/en-US",
            "https://wd3.myworkdaysite.com/en-US/recruiting/acme/job/123",
        ):
            self.assertEqual(mod.match_ats(bad_wd), (None, None), msg=f"Should reject {bad_wd}")
        self.assertEqual(
            mod.extract_urls_from_html('"https://acme.wd3.myworkdayjobs.com/Careers\\");'),
            ["https://acme.wd3.myworkdayjobs.com/Careers"],
        )

    def test_level12_crawl_does_not_return_ats_marketing_link(self):
        import asyncio

        with patch.dict(sys.modules, {"scrapling": MagicMock(), "scrapling.fetchers": MagicMock()}):
            mod = _load_module("level12_crawl_mod", "level1&2/level1&2.py")

        page = MagicMock()
        page.status = 200
        page.url = "https://acme.com/"
        page.get_all_text.return_value = "Welcome"
        anchor = MagicMock()
        anchor.attrib = {"href": "https://www.greenhouse.io/careers"}
        anchor.text = "Careers"
        page.css.return_value = [anchor]

        async def fake_fetch(*_args, **_kwargs):
            return page

        for href in ("https://www.greenhouse.io/careers", "https://www.keka.com/hr-software"):
            anchor.attrib = {"href": href}
            with patch.object(mod, "fetch_static", side_effect=fake_fetch):
                res = asyncio.run(mod.crawl_with_depth("https://acme.com", max_depth=1))
                self.assertIsNone(res, href)

        anchor.attrib = {"href": "https://boards.greenhouse.io/acme"}
        with patch.object(mod, "fetch_static", side_effect=fake_fetch):
            res = asyncio.run(mod.crawl_with_depth("https://acme.com", max_depth=1))
            self.assertEqual(res["job_url"], "https://acme.com/")

    def test_location_formatting_keys_by_source_and_skips_unknown(self):
        import location_formatting as lf

        updates = []

        class FakeTable:
            def __init__(self, name):
                self.name = name
                self.filters = {}
                self.payload = None

            def select(self, *_):
                return self

            def or_(self, *_):
                return self

            def order(self, *_):
                return self

            def range(self, start, end):
                self.window = (start, end)
                return self

            def in_(self, col, vals):
                self.filters[col] = vals
                return self

            def eq(self, col, val):
                self.filters[col] = val
                return self

            def update(self, payload):
                self.payload = payload
                return self

            def execute(self):
                if self.payload is not None:
                    updates.append((self.filters["source_table"], self.filters["job_id"], self.payload["location"]))
                    return MagicMock(data=[{"id": i} for i in self.filters["job_id"]])
                if self.name == lf.TARGET_TABLE:
                    return MagicMock(
                        data=[
                            {"job_id": 1, "source_table": "jobs"},
                            {"job_id": 1, "source_table": "jobs_sustain"},
                            {"job_id": 2, "source_table": "jobs"},
                            {"job_id": 3, "source_table": "bogus"},
                        ]
                    )
                if self.name == "jobs":
                    return MagicMock(data=[{"id": 1, "location": "Bengaluru"}, {"id": 2, "location": "Mystery"}])
                return MagicMock(data=[{"id": 1, "location": "Pune"}])

        fake_db = MagicMock()
        fake_db.table.side_effect = FakeTable
        fake_enr = MagicMock()
        fake_enr.complete.return_value = None

        with patch.object(lf, "create_supabase_from_env", return_value=fake_db), patch.object(
            lf, "Enrichment", return_value=fake_enr
        ), patch.dict("os.environ", {"LOCATION_LIMIT": "10"}):
            lf.run()

        self.assertEqual(
            sorted(updates),
            [
                ("jobs", [1], "Bangalore, Karnataka, India"),
                ("jobs_sustain", [1], "Pune, Maharashtra, India"),
            ],
        )

    def test_lever_partial_and_smart_label_and_oracle_seed_fallback(self):
        with patch.dict(
            sys.modules,
            {"playwright": MagicMock(), "playwright.async_api": MagicMock(), "playwright.sync_api": MagicMock()},
        ):
            lever = _load_module("lever_mod", "level4/lever_git.py")
            smart = _load_module("smart_mod", "level4/smart_git.py")
            oracle = _load_module("oracle_mod", "Sustainability/oracle_common.py")

        first_page = [{"text": "Eng", "hostedUrl": f"https://jobs.lever.co/acme/{i}"} for i in range(lever.API_LIMIT)]
        with patch.object(lever, "_get_json_list", side_effect=[first_page, None]):
            jobs, status = lever.fetch_lever_api(MagicMock(), "https://jobs.lever.co/acme", "sid")
        self.assertEqual(len(jobs), lever.API_LIMIT)
        self.assertEqual(status, "partial")

        self.assertEqual(smart._label("not-a-dict"), "")
        self.assertEqual(smart._label({"label": "Full-time"}), "Full-time")

        pw_ctx = MagicMock()
        pw_page = MagicMock()
        pw_page.goto.return_value = MagicMock(status=404)
        pw_ctx.new_page.return_value = pw_page
        pw_browser = MagicMock()
        pw_browser.new_context.return_value = pw_ctx
        pw_cm = MagicMock()
        pw_cm.__enter__.return_value.chromium.launch.return_value = pw_browser
        oracle._COOKIE_JAR_CACHE.clear()
        with patch.object(oracle, "sync_playwright", return_value=pw_cm), patch.object(
            oracle, "_probe_plain_api", return_value=True
        ) as probe:
            self.assertTrue(oracle._seed_cookies("https://fa.oraclecloud.com", "CX_1"))
            probe.assert_called_once()

    def test_level5_sustain_matches_hsse(self):
        with patch.dict(sys.modules, {"supabase": MagicMock()}):
            with patch.dict("os.environ", {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_KEY": "k"}):
                mod = _load_module("l5s_mod", "Sustainability/level5_sustain.py")
        self.assertTrue(any(pattern and __import__("re").search(pattern, "hsse manager") for pattern, _ in mod.KEYWORD_RULES))

    def test_level3_dedupes_ats_url_and_marks_duplicate_company(self):
        import asyncio

        fake_pw = MagicMock()
        with patch.dict(sys.modules, {"playwright": fake_pw, "playwright.async_api": fake_pw}):
            mod = _load_module("level3_dedup_mod", "level3/level3.py")

        companies = [
            {"id": "1", "name": "Existing", "homepage_url": "https://acme.example", "careers_url": "https://acme.example/jobs", "status": "scanned"},
            {"id": "2", "name": "DupHome", "homepage_url": "https://www.acme.example/", "careers_url": "https://acme.example/careers", "status": None},
            {"id": "3", "name": "DupATS", "homepage_url": "https://brand.example", "careers_url": "https://brand.example/careers", "status": None},
        ]
        ats_rows = [{"company_id": "1", "ats_url": "https://boards.greenhouse.io/acme"}]
        updates = []
        inserts = []

        class FakeTable:
            def __init__(self, name):
                self.name = name
                self.filters = {}
                self.payload = None
                self.is_insert = False

            def update(self, payload):
                self.payload = payload
                return self

            def insert(self, payload):
                self.is_insert = True
                self.payload = payload
                return self

            def eq(self, col, val):
                self.filters[col] = val
                return self

            def execute(self):
                if self.is_insert:
                    inserts.append((self.name, self.payload))
                    return MagicMock(data=[self.payload])
                if self.payload is not None:
                    updates.append((self.filters["id"], self.payload["status"]))
                    return MagicMock(data=[self.payload])
                return MagicMock(data=[])

        fake_db = MagicMock()
        fake_db.table.side_effect = FakeTable
        fake_pw_cm = MagicMock()
        fake_ctx = MagicMock()
        fake_ctx.route = MagicMock(return_value=asyncio.sleep(0))
        fake_ctx.new_page = MagicMock(return_value=asyncio.sleep(0))
        fake_ctx.close = MagicMock(return_value=asyncio.sleep(0))
        fake_browser = MagicMock()
        fake_browser.new_context = MagicMock(return_value=asyncio.sleep(0))
        fake_browser.close = MagicMock(return_value=asyncio.sleep(0))

        async def _fake_async_ctx():
            return fake_ctx

        async def _fake_page():
            pg = MagicMock()
            pg.close = MagicMock(return_value=asyncio.sleep(0))
            return pg

        fake_browser.new_context = lambda **_: _fake_async_ctx()
        fake_ctx.new_page = lambda: _fake_page()

        async def _fake_launch(**_):
            return fake_browser

        fake_pw_cm.__aenter__ = lambda self: asyncio.sleep(0, result=MagicMock(chromium=MagicMock(launch=_fake_launch)))
        fake_pw_cm.__aexit__ = lambda self, *a: asyncio.sleep(0, result=False)

        with (
            patch.object(mod, "create_supabase_from_env", return_value=fake_db),
            patch.object(mod, "fetch_all_rows", side_effect=[companies, ats_rows]),
            patch.object(mod, "scrape_page", return_value=("Greenhouse", "https://boards.greenhouse.io/acme/")),
            patch.dict(sys.modules, {"playwright.async_api": MagicMock(async_playwright=lambda: fake_pw_cm)}),
        ):
            asyncio.run(mod.run())

        self.assertEqual(inserts, [])
        self.assertEqual(sorted(updates), [("2", "duplicate company"), ("3", "duplicate ats")])


if __name__ == "__main__":
    unittest.main()
