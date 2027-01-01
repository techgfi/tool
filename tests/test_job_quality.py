import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
from bs4 import BeautifulSoup
from postgrest import SyncPostgrestClient

from job_quality import (
    experience_patch,
    interleave,
    listing_status,
    required_experience,
    requisition,
    security_role,
)
from maintenance import clean_legacy, closure_action, repair, run
from publishing import dedup_keys
from scraper_utils import is_sustainability_title
from zoho_detail import parse_detail

URL = "https://example.zohorecruit.in/jobs/Careers/1234567890123/Engineer"
CLOSED = '<div class="sorry-block"><h2>Sorry,</h2><h4>This job posting is no longer available.</h4></div>'
OPEN = """<div class="cw-crawlable-job">
<h1>Project Engineer</h1><ul><li>Date Opened: 2026-12-24</li><li>City: Jaipur</li>
<li>Work Experience: 5-10 years</li><li>Country: India</li>
<li>Closing Date: 2027-01-20</li><li>Assigned Recruiter(s): Private</li></ul>
<h2>Job Description</h2><p>Plan solar projects.</p><p>Manage delivery.</p></div>"""


class QualityTests(unittest.TestCase):
    def test_zoho_detail_includes_only_job_body_and_labeled_fields(self):
        result = parse_detail(BeautifulSoup(OPEN, "html.parser"))
        self.assertEqual(result["title"], "Project Engineer")
        self.assertEqual(result["posted"], "2026-12-24")
        self.assertEqual(result["experience"], "5-10 years")
        self.assertEqual(result["raw_location"], "Jaipur, India")
        self.assertEqual(
            result["description"], "Plan solar projects.\nManage delivery."
        )
        self.assertFalse(
            parse_detail(BeautifulSoup(CLOSED, "html.parser"))["description"]
        )
        classic = '<div class="cw-jobdescription">Existing layout</div>'
        self.assertEqual(
            parse_detail(BeautifulSoup(classic, "html.parser"))["description"],
            "Existing layout",
        )
        # Empty placeholder div does not shadow populated description; <ul> bullets & closing date captured.
        rich = (
            '<div class="job-dec-block_new">   </div>'
            '<div class="cw-crawlable-job"><h1>Grid Lead</h1>'
            '<ul><li>Closing Date: 2027-02-15</li></ul>'
            '<h2>Job Description</h2><p>Lead grid projects.</p>'
            '<ul><li>Reports to: Director of Engineering</li></ul></div>'
        )
        parsed = parse_detail(BeautifulSoup(rich, "html.parser"))
        self.assertIn("Reports to: Director of Engineering", parsed["description"])
        self.assertEqual(parsed["expiry_date"], "2027-02-15")

    def test_experience_and_ambiguity(self):
        for text, result in [
            ("Experience: 5–10 Years", (5, 10)),
            ("Minimum 2 - 4 years’ experience in safety", (2, 4)),
            ("8 to 12+ years of relevant experience", (8, None)),
            ("At least 10 years of work experience", (10, None)),
            ("Requirements: 5-7 years of recruiting experience", (5, 7)),
            ("Minimum 5 years of engineering experience", (5, None)),
            ("3-5 years of solar PV experience", (3, 5)),
            ("5+ years of hands-on Python experience", (5, None)),
            ("At least 2 years working with AutoCAD", (2, None)),
            ("Minimum 5 years in renewable energy", (5, None)),
            ("Experience of 3-5 years", (3, 5)),
            ("Experience: minimum 5 years", (5, None)),
            (
                "We have 20 years of experience.\nJob Description\n5+ years experience",
                (5, None),
            ),
            (
                "<p>3-5 years of experience in solar engineering.</p><p>MBA preferred.</p>",
                (3, 5),
            ),
            (
                "<ul><li>4-7 years of relevant experience</li><li>LEED certification preferred</li></ul>",
                (4, 7),
            ),
            ("<p>We require 4-6 years of experience in BESS.</p>", (4, 6)),
            ("<p>Our ideal candidate has 5+ years of experience.</p>", (5, None)),
            (
                "<p>5+ years experience in sales. Prior EV experience is a plus.</p>",
                (5, None),
            ),
            ("Our company has 30 years of experience", (None, None)),
            ("Our team brings 15 years of experience", (None, None)),
            ("We bring 10 years of combined experience", (None, None)),
            ("We've 12 years of experience", (None, None)),
            ("20 years in the industry", (None, None)),
            ("Established 100 years ago with deep experience", (None, None)),
            ("100 years of excellence", (None, None)),
            ("Contract for minimum 2 years", (None, None)),
            ("5 years of experience preferred", (None, None)),
            ("5+ years experience in B.Tech preferred", (None, None)),
            (
                "8 years of experience and 2 years of experience managing staff",
                (None, None),
            ),
            ("Build a million cars in the next 5 years", (None, None)),
            ("10-5 years experience", (None, None)),
            ("Contract for 2 years", (None, None)),
        ]:
            with self.subTest(text=text):
                self.assertEqual(required_experience(text), result)
        for row in [{"min_ex": 0}, {"max_ex": 4}, {"experience_range": "Entry level"}]:
            self.assertEqual(experience_patch(row, "5 years experience"), {})

    def test_title_relevance(self):
        for title in (
            "Customer Service - Car Finance - New Car - PV",
            "Area Manager - Auto Finance - PV",
            "Collections Manager - PV",
            "Branch Manager - PV Loans",
            "Regional Manager - PV",
            "Credit Manager - PV",
            "Relationship Manager - PV",
            "Sales Manager - PV",
            "Commercial Vehicle Finance Officer",
            "CV Finance Manager",
        ):
            with self.subTest(reject=title):
                self.assertFalse(is_sustainability_title(title))
        for title in (
            "Solar PV Finance Analyst",
            "PV Design Engineer",
            "Regional Sales Manager - Rooftop PV",
            "Commercial Vehicle EV Charging Lead",
            "ESG Analyst - Auto Finance",
            "Green Finance - Commercial Vehicle",
        ):
            with self.subTest(keep=title):
                self.assertTrue(is_sustainability_title(title))
        self.assertTrue(
            security_role(
                "Senior Security Analyst – Security Operations & Incident Response"
            )
        )
        self.assertTrue(security_role("Senior Security Analyst", "Security Operations"))
        self.assertTrue(security_role("Security Operations Analyst", "Operations"))
        self.assertFalse(security_role("Warehouse Operations Manager", "Operations"))
        self.assertEqual(
            repair(
                {
                    "title": "Security Operations Analyst",
                    "department": "Operations & Supply Chain",
                    "min_ex": 2,
                    "generated_description": "",
                },
                None,
            ),
            {"department": "IT & Systems"},
        )

    def test_tenant_scoped_identifiers(self):
        self.assertTrue(
            dedup_keys({"job_url": URL})
            & dedup_keys({"job_url": URL.replace("Engineer", "Updated?x=1")})
        )
        self.assertNotEqual(
            requisition(URL), requisition(URL.replace("example.", "another."))
        )
        base = "https://jobs.smartrecruiters.com/AFRY/744000166647619"
        self.assertEqual(requisition(base), requisition(base + "-engineer?ref=foo"))
        self.assertNotEqual(
            requisition(base), requisition(base.replace("AFRY", "Other"))
        )

    def test_round_robin_preserves_order_and_cursor(self):
        rows = [{"id": i, "company_name": c} for i, c in zip([5, 4, 3, 2, 1], "AAABB")]
        self.assertEqual(
            [x["id"] for x in interleave(rows, lambda x: x)], [5, 2, 4, 1, 3]
        )
        self.assertEqual(rows[-1]["id"], 1)

    @patch("job_quality.requests.get")
    def test_closed_signal_requires_exact_markup_and_trusted_host(self, get):
        for url in [
            URL.replace("in/", "in.invalid/"),
            URL.replace("https:", "http:"),
            URL.replace("example.", "user@example."),
        ]:
            self.assertEqual(listing_status(url), "unknown")
        get.assert_not_called()
        response = get.return_value.__enter__.return_value
        response.raw.read.return_value = CLOSED.encode()
        for code in [301, 403, 429, 500]:
            response.status_code = code
            self.assertEqual(listing_status(URL), "unknown")
        for code in [404, 410]:
            response.status_code = code
            self.assertEqual(listing_status(URL), "gone")
        response.status_code = 200
        self.assertEqual(listing_status(URL), "closed")
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        response.raw.read.return_value = OPEN.encode()
        self.assertEqual(listing_status(URL), "listed")
        response.raw.read.return_value = (CLOSED + OPEN).encode()
        self.assertNotEqual(listing_status(URL), "closed")
        smart_url = "https://jobs.smartrecruiters.com/AFRY/744000166647619-engineer"
        response.status_code = 404
        self.assertEqual(listing_status(smart_url), "gone")
        response.status_code = 200
        response.raw.read.return_value = b"<h1>This job posting is no longer available.</h1>"
        self.assertEqual(listing_status(smart_url), "closed")
        response.raw.read.return_value = b'<h1 class="job-title">Eng</h1><a id="st-apply" data-sr-track="apply">Apply</a>'
        self.assertEqual(listing_status(smart_url), "listed")

    def test_independent_checks_and_recovery(self):
        now = datetime.now(timezone.utc)
        row = {"job_url": URL}
        for hours, action in [
            (2, None),
            (12, "closed"),
            (48, "closed"),
            (73, "suspect"),
        ]:
            prior = dict(row, checked_at=(now - timedelta(hours=hours)).isoformat())
            self.assertEqual(closure_action(row, prior, "closed", now), action)
            self.assertEqual(closure_action(row, prior, "gone", now), action)
            self.assertEqual(closure_action(row, prior, "unknown", now), "reset")
            self.assertEqual(
                closure_action({"job_url": "changed"}, prior, "closed", now), "suspect"
            )

    def test_legacy_repair(self):
        role = "Design solar facilities and train local installation teams. " * 10
        text = f"ROLE\n- ### Company Description\n- About us\n- ### Job Description\n- {role}\n- ### Qualifications\n- Licensed engineer with field experience\n- ### Additional Info\n- Strong written communication skills"
        cleaned = clean_legacy(text)
        self.assertNotIn("###", cleaned)
        self.assertIn("Strong written communication", cleaned)
        self.assertIsNone(clean_legacy(text + "\n- Salary 5 LPA"))
        self.assertIsNone(clean_legacy("ROLE\n- Incomplete"))

    @patch("maintenance.time.sleep")
    @patch("maintenance.listing_status", return_value="closed")
    def test_preview_is_read_only_and_apply_only_marks_suspect(self, status, sleep):
        posts = []

        def handler(request):
            if request.method == "POST":
                posts.append(json.loads(request.content))
                return httpx.Response(201, json=[posts[-1]])
            self.assertEqual(request.method, "GET")
            if (
                request.url.path.endswith("jobs_uploadable_wp")
                and request.url.params["id"] == "gt.0"
            ):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 42,
                            "source_table": "jobs",
                            "job_id": 8,
                            "is_synced": True,
                            "expiry_date": None,
                            "job_url": URL,
                        }
                    ],
                )
            return httpx.Response(200, json=[])

        db = SyncPostgrestClient(
            "https://example.invalid",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        self.assertEqual(run(db)["suspect"], 1)
        self.assertEqual(posts, [])
        run(db, apply=True)
        self.assertEqual([r["action"] for r in posts], ["suspect"])

    def test_only_recover_live_missing_dates_and_preserve_old_employer_dates(self):
        from level4.zoho_git import recover_missing_dates

        updates = []

        def handler(request):
            if request.method == "GET":
                self.assertEqual(request.url.params["published_date"], "is.null")
                self.assertEqual(
                    request.url.params["original_description"], "not.is.null"
                )
                return httpx.Response(
                    200,
                    json=[
                        {"id": 42, "job_url": URL},
                        {"id": 43, "job_url": URL.replace("example.", "other.")},
                    ],
                )
            self.assertEqual(request.method, "PATCH")
            self.assertEqual(request.url.params["published_date"], "is.null")
            self.assertEqual(request.url.params["id"], "eq.42")
            updates.append(json.loads(request.content))
            return httpx.Response(200, json=[{"id": 42}])

        db = SyncPostgrestClient(
            "https://example.invalid",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        with patch(
            "level4.zoho_git._http_get_html",
            return_value=OPEN.replace("2026-12-24", "2020-04-01"),
        ) as fetch:
            recover_missing_dates(db, [{"job_url": URL}])
            fetch.assert_called_once()
        self.assertEqual(updates, [{"published_date": "2020-04-01"}])
        with patch("level4.zoho_git._http_get_html", return_value=CLOSED):
            recover_missing_dates(db, [{"job_url": URL}])
        self.assertEqual(len(updates), 1)

    def test_confirmed_count_excludes_conflicts_and_unverified_inserts(self):
        from collections import Counter

        from publishing import insert_jobs

        def handler(request):
            return httpx.Response(201, json=[{"job_id": 1}, {"job_id": 3}])

        db = SyncPostgrestClient(
            "https://example.invalid",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        stats = Counter()
        insert_jobs(db, [{"job_id": i} for i in (1, 2, 3)], stats, {1, 2})
        self.assertEqual(stats["confirmed_listed"], 1)
        self.assertEqual(stats["already_present"], 1)
        self.assertEqual(stats["inserted"], 2)

    def test_maintenance_dedupes_slug_and_utm_variants_and_filters_all_blank_experience(self):
        seen_id_filters = []
        slug_url = "https://example.zohorecruit.in/jobs/Careers/1234567890123/Renamed-Role?utm_source=x"

        def handler(request):
            if request.url.path.endswith("jobs_uploadable_wp"):
                if request.url.params["id"] == "gt.0":
                    return httpx.Response(
                        200,
                        json=[
                            {
                                "id": 1,
                                "source_table": "jobs",
                                "job_id": 10,
                                "is_synced": True,
                                "expiry_date": None,
                                "job_url": URL,
                                "title": "Engineer",
                                "department": "Engineering",
                                "generated_description": "",
                                "min_ex": None,
                                "max_ex": None,
                                "experience_range": None,
                            },
                            {
                                "id": 2,
                                "source_table": "jobs",
                                "job_id": 11,
                                "is_synced": True,
                                "expiry_date": None,
                                "job_url": slug_url,
                                "title": "Renamed Role",
                                "department": "Engineering",
                                "generated_description": "",
                                "min_ex": None,
                                "max_ex": 4,
                                "experience_range": None,
                            },
                            {
                                "id": 3,
                                "source_table": "jobs",
                                "job_id": 12,
                                "is_synced": True,
                                "expiry_date": None,
                                "job_url": "https://example.com/non-ats/12",
                                "title": "Analyst",
                                "department": "Finance",
                                "generated_description": "",
                                "min_ex": None,
                                "max_ex": None,
                                "experience_range": "3-5 yrs",
                            },
                        ],
                    )
                return httpx.Response(200, json=[])
            if request.url.path.endswith("/jobs"):
                seen_id_filters.append(request.url.params["id"])
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[])

        db = SyncPostgrestClient(
            "https://example.invalid",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        stats = run(db, apply=False, repairs=True, check_links=False)
        self.assertEqual(stats["duplicate"], 1)
        self.assertEqual(seen_id_filters, ["in.(10)"])

    def test_experience_only_never_expires_duplicates_or_calls_employers(self):
        row = dict(id=1, source_table="jobs", job_id=10, is_synced=True,
                   expiry_date=None, job_url="https://jobs.smartrecruiters.com/Test/1234567890-role",
                   title="Security Engineer", department="Operations & Supply Chain",
                   min_ex=None, max_ex=None, experience_range=None)
        def handler(request):
            if request.url.path.endswith("/jobs_uploadable_wp") and request.url.params["id"] == "gt.0":
                return httpx.Response(200, json=[row, dict(row, id=2, job_id=11)])
            if request.url.path.endswith("/jobs"):
                return httpx.Response(200, json=[dict(id=10, original_description="Minimum 3 years of experience.")])
            return httpx.Response(200, json=[])
        db = SyncPostgrestClient("https://example.invalid",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        with patch("maintenance.listing_status") as check:
            stats = run(db, experience_only=True)
            check.assert_not_called()
        self.assertEqual(dict(stats), {"repair": 1})

    def test_recover_missing_dates_skips_closed_rows_without_starving_healthy_row(self):
        from level4.zoho_git import recover_missing_dates

        urls = [
            f"https://example.zohorecruit.in/jobs/Careers/{1234567890100 + i}/Role"
            for i in range(11)
        ]
        updates = []

        def handler(request):
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json=[{"id": i + 1, "job_url": u} for i, u in enumerate(urls)],
                )
            updates.append((request.url.params["id"], json.loads(request.content)))
            return httpx.Response(200, json=[{"id": 11}])

        db = SyncPostgrestClient(
            "https://example.invalid",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        responses = [CLOSED] * 10 + [OPEN.replace("2026-12-24", "2026-12-10")]
        with patch("level4.zoho_git._http_get_html", side_effect=responses) as fetch:
            recover_missing_dates(db, [{"job_url": u} for u in urls])
            self.assertEqual(fetch.call_count, 11)
        self.assertEqual(updates, [("eq.11", {"published_date": "2026-12-10"})])

    @patch("maintenance.time.sleep")
    @patch("maintenance.listing_status")
    def test_maintenance_isolates_row_errors_and_checks_smartrecruiters_gone(self, status, _sleep):
        smart_url = "https://jobs.smartrecruiters.com/AFRY/744000166647619-engineer"
        status.side_effect = lambda u: "gone" if u == smart_url else "listed"
        posted = []

        def handler(request):
            if request.method == "POST":
                body = json.loads(request.content)
                if body["publication_id"] == 2:
                    return httpx.Response(400, json={"code": "P0001", "message": "No retained original"})
                posted.append(body)
                return httpx.Response(201, json=[body])
            if request.url.path.endswith("jobs_uploadable_wp") and request.url.params["id"] == "gt.0":
                return httpx.Response(
                    200,
                    json=[
                        {"id": 1, "source_table": "jobs", "job_id": 10, "is_synced": True, "expiry_date": None, "job_url": URL, "title": "Eng", "generated_description": ""},
                        {"id": 2, "source_table": "jobs", "job_id": 11, "is_synced": True, "expiry_date": None, "job_url": URL + "-dup?utm=1", "title": "Eng", "generated_description": ""},
                        {"id": 3, "source_table": "jobs", "job_id": 12, "is_synced": True, "expiry_date": None, "job_url": smart_url, "title": "Smart Eng", "generated_description": ""},
                    ],
                )
            return httpx.Response(200, json=[])

        db = SyncPostgrestClient(
            "https://example.invalid",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        stats = run(db, apply=True, repairs=True, check_links=True)
        self.assertEqual(stats["row_errors"], 1)
        self.assertEqual(stats["smart_gone"], 1)
        self.assertEqual(stats["suspect"], 1)
        self.assertEqual(stats["closure_signals"], 1)
        self.assertEqual([(p["publication_id"], p["action"]) for p in posted], [(3, "suspect")])


def test_employer_specialties_win_over_generic_management():
    from job_quality import title_department
    for title, department in [
        ("Associate (HSE)", "EHS / HSE (Environmental Health & Safety)"),
        ("Principal Ecologist", "Ecology & Biodiversity"),
        ("Officer - Stores", "Operations & Supply Chain"),
        ("Assistant Manager - Module Quality", "Quality Assurance & Testing"),
        ("Dy. Manager- Recruitment", "Human Resources & Talent"),
        ("Data Engineer", "Data Science & AI/ML"),
        ("Consultant- M&A", "Finance & Accounting"),
        ("Deputy Manager - PPC (Production Planning & Control)", "Operations & Supply Chain"),
        ("Manager - PPC Advertising", None),
        ("Water Quality Specialist", None),
    ]:
        assert title_department(title) == department, title
