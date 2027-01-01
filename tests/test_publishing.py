from datetime import date, datetime, timedelta, timezone
import importlib
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

import httpx
from postgrest import SyncPostgrestClient

from publishing import (
    _NON_COMPANY_HOST_SUFFIXES,
    Enrichment,
    canonical_job_url,
    clean_company_website,
    company_aliases,
    company_domain,
    dedup_keys,
    description_issue,
    enforce_structural_rules,
    normalize_dedup_location,
    normalize_published_at,
    plain_text,
    publish,
)

TEXT = "Design and maintain solar systems for residential customers. " * 8


def client(handler):
    return SyncPostgrestClient(
        "https://example.invalid",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


class EnrichmentTests(unittest.TestCase):
    @patch.dict(os.environ, {"API_KEY1": "bad", "API_KEY2": "good"}, clear=True)
    @patch("publishing.Groq")
    def test_unauthorized_key_retired_across_jobs_and_location_calls(self, groq):
        error = Exception("private provider response")
        error.status_code = 401
        create = groq.return_value.chat.completions.create
        create.side_effect = error
        service = Enrichment()
        groq.assert_called_once_with(api_key="bad", timeout=30, max_retries=0)
        with patch("builtins.print") as log:
            self.assertIsNone(service.complete(TEXT))
            self.assertIsNone(service.complete("location"))
            self.assertNotIn("private", str(log.call_args_list))
            self.assertIn("API_KEY1", str(log.call_args_list))
        self.assertEqual(create.call_count, 1)

    @patch.dict(os.environ, {"API_KEY1": "bad"}, clear=True)
    @patch("publishing.Groq")
    def test_all_unauthorized_holds_jobs(self, groq):
        error = Exception()
        error.status_code = 401
        create = groq.return_value.chat.completions.create
        create.side_effect = error
        service = Enrichment()
        for _ in range(2):
            self.assertEqual(service.description(TEXT), "")
        self.assertEqual(create.call_count, 1)
        self.assertEqual(service.fallbacks, 2)

    @patch.dict(os.environ, {"API_KEY1": "limited"}, clear=True)
    @patch("publishing.Groq")
    def test_rate_limit_uses_next_model_and_cools_down(self, groq):
        error = Exception()
        error.status_code = 429
        create = groq.return_value.chat.completions.create
        reply = MagicMock()
        reply.choices[0].finish_reason = "stop"
        reply.choices[0].message.content = "Mumbai"
        create.side_effect = [error, reply, reply]
        service = Enrichment()
        self.assertEqual(service.complete("location"), "Mumbai")
        self.assertEqual(service.complete("location"), "Mumbai")
        models = [call.kwargs["model"] for call in create.call_args_list]
        self.assertNotEqual(models[0], models[1])
        self.assertEqual(models[1], models[2])

    @patch.dict(os.environ, {"API_KEY1": "limited"}, clear=True)
    @patch("publishing.Groq")
    def test_description_waits_for_first_available_model_within_budget(self, groq):
        clock = [0.0]

        def limited(seconds):
            error = Exception()
            error.status_code = 429
            error.response = httpx.Response(429, headers={"Retry-After": str(seconds)})
            return error

        create = groq.return_value.chat.completions.create
        reply = MagicMock()
        reply.choices[0].finish_reason = "stop"
        reply.choices[0].message.content = "ROLE\n- " + TEXT
        create.side_effect = [limited(30), limited(5), reply, limited(10)]
        service = Enrichment()
        service.wait_budget = 6
        with patch("publishing.time.monotonic", side_effect=lambda: clock[0]), patch(
            "publishing.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        ) as sleep:
            self.assertTrue(service.description(TEXT))
            self.assertEqual(service.description(TEXT), "")
            sleep.assert_called_once_with(5)
            self.assertEqual(service.wait_budget, 1)
            self.assertEqual(create.call_count, 4)

    @patch.dict(os.environ, {"API_KEY1": "limited"}, clear=True)
    @patch("publishing.Groq")
    def test_long_quota_reset_does_not_block_run(self, groq):
        error = Exception()
        error.status_code = 429
        error.response = httpx.Response(429, headers={"retry-after": "3600"})
        create = groq.return_value.chat.completions.create
        create.side_effect = error
        service = Enrichment()
        with patch("publishing.time.sleep") as sleep:
            self.assertEqual(service.description(TEXT), "")
            self.assertEqual(service.complete("location"), None)
            sleep.assert_not_called()
            self.assertEqual(create.call_count, 2)

    def test_quality(self):
        self.assertEqual(description_issue("ROLE\n- Develop multi-year strategy for"), "unfinished")
        self.assertEqual(description_issue("ROLE\n- " + TEXT + "\n- Support"), "unfinished")
        self.assertEqual(description_issue("ROLE\n- " + TEXT + "\n- Coordinate rollouts –"), "unfinished")
        self.assertEqual(description_issue("ROLE\n- " + TEXT + "\n- ### Company Description"), "boilerplate")
        self.assertEqual(description_issue("ROLE\n- " + TEXT + "\n- <b>Apply now</b>"), "boilerplate")
        self.assertEqual(description_issue("ROLE\n- " + TEXT, 1275), "thin")
        self.assertEqual(description_issue("ROLE\n- " + "Vi söker dig som har erfarenhet av att arbeta med oss. " * 10), "language")
        self.assertEqual(
            description_issue(
                "ROLE\n- "
                + "Nous recherchons un ingénieur expérimenté pour rejoindre notre équipe dédiée aux énergies renouvelables à Paris. "
                * 6
            ),
            "language",
        )
        self.assertEqual(
            description_issue(
                "ROLE\n- "
                + TEXT
                + "\n- "
                + "Vi söker dig som har erfarenhet av att arbeta med hållbar utveckling och projektledning. "
                * 4
            ),
            "language",
        )
        # Valid angle-bracket comparisons and "about using/users" must not trigger boilerplate rejection.
        self.assertIsNone(
            description_issue("ROLE\n- " + TEXT + "\n- Deliver systems with <5 years lag and >99% uptime for budgets <$1M and >$500k.")
        )
        self.assertIsNone(
            description_issue("ROLE\n- " + TEXT + "\n- Educate clients about using solar telemetry and about users adopting EVs.")
        )
        self.assertEqual(description_issue("ROLE\n- " + TEXT + "\n- About us"), "boilerplate")
        self.assertEqual(description_issue("ROLE\n- " + TEXT + "\n- About the company"), "boilerplate")
        # Short bullets are allowed in REQUIREMENTS/BENEFITS, just not in ROLE.
        self.assertIsNone(
            description_issue(
                "ROLE\n- " + TEXT + "\n\nREQUIREMENTS\n- Python\n- SQL\n\nBENEFITS\n- Health insurance"
            )
        )
        self.assertIsNone(description_issue("ROLE\n- " + TEXT))

    def test_plain_text_strips_style_and_script(self):
        html = "<style>body{font-family:Arial;margin:0}</style><script>var x=1;</script><p>Solar Engineer in Mumbai.</p>"
        self.assertEqual(plain_text(html), "Solar Engineer in Mumbai.")

    def test_enforce_structural_rules_normalizes_markdown_and_bullets(self):
        raw = (
            "## **KEY RESPONSIBILITIES:**\n"
            "* **Ownership:** Lead solar rollouts across India\n"
            "•Preserve **kwargs support in API tooling\n"
            "-Design electrical layouts for commercial roofs\n"
            "---\n"
            "**MINIMUM QUALIFICATIONS**\n"
            "- Python\n"
            "### BENEFITS & PERKS:\n"
            "- Health insurance\n"
        )
        out = enforce_structural_rules(raw)
        self.assertEqual(
            out,
            "ROLE\n"
            "- Ownership: Lead solar rollouts across India\n"
            "- Preserve **kwargs support in API tooling\n"
            "- Design electrical layouts for commercial roofs\n\n"
            "REQUIREMENTS\n"
            "- Python\n\n"
            "BENEFITS\n"
            "- Health insurance",
        )

    @patch.dict(os.environ, {"API_KEY1": "test"}, clear=True)
    @patch("publishing.Groq")
    def test_400_falls_through_to_next_model(self, groq):
        error = Exception("unsupported param")
        error.status_code = 400
        reply = MagicMock()
        reply.choices[0].finish_reason = "stop"
        reply.choices[0].message.content = "Mumbai"
        create = groq.return_value.chat.completions.create
        create.side_effect = [error, reply]
        self.assertEqual(Enrichment().complete("location"), "Mumbai")
        self.assertEqual(create.call_count, 2)

    @patch.dict(os.environ, {"API_KEY1":"test"}, clear=True)
    @patch("publishing.Groq")
    def test_truncated_completion_never_published(self, groq):
        response = groq.return_value.chat.completions.create.return_value
        response.choices[0].message.content = "ROLE\n- " + TEXT
        response.choices[0].finish_reason = "length"
        svc = Enrichment()
        self.assertEqual(svc.description(TEXT), "")
        self.assertEqual(svc.reason, "truncated")

    @patch.dict(os.environ, {}, clear=True)
    def test_invalid_output(self):
        service = Enrichment()
        service.complete = lambda *a, **kw: "No role provided"
        self.assertEqual(service.description(TEXT), "")

    def test_normalize_published_at(self):
        today = date(2026, 12, 28)
        self.assertEqual(normalize_published_at("2026-12-31", today=today), ("2026-12-28", True))
        self.assertEqual(normalize_published_at("2026-12-31T10:00:00Z", today=today), ("2026-12-28", True))
        self.assertEqual(normalize_published_at("2026-12-28", today=today), ("2026-12-28", False))
        self.assertEqual(normalize_published_at("2026-12-01", today=today), ("2026-12-01", False))
        with self.assertRaises(ValueError):
            normalize_published_at("not-a-date", today=today)

    def test_dedup_helpers(self):
        self.assertEqual(
            canonical_job_url("https://www.Example.com/jobs/42/?utm_source=x&ref=abc&id=7#apply"),
            canonical_job_url("http://example.com/jobs/42?id=7"),
        )
        self.assertNotEqual(
            canonical_job_url("https://example.com/jobs?id=7"),
            canonical_job_url("https://example.com/jobs?id=8"),
        )
        self.assertIn("f4f", company_aliases("Farmers for Forests (F4F)"))
        self.assertIn("f4f", company_aliases("F4F"))
        self.assertEqual(company_aliases("Unknown"), set())
        self.assertNotIn("india", company_aliases("Acme (India)"))
        self.assertFalse(company_aliases("Acme (India)") & company_aliases("Beta (India)"))
        self.assertEqual(company_domain("https://www.farmersforforests.org/about"), "farmersforforests.org")
        self.assertEqual(company_domain("https://acme.darwinbox.in/ms/candidateapi/job"), "")
        self.assertEqual(company_domain("https://www.linkedin.com/company/acme"), "")
        self.assertEqual(
            normalize_dedup_location("Bengaluru, Karnataka, India"),
            normalize_dedup_location("Bangalore, Karnataka, India"),
        )
        self.assertEqual(
            normalize_dedup_location("Gurgaon"),
            normalize_dedup_location("Gurugram, Haryana, India"),
        )
        self.assertEqual(
            normalize_dedup_location("Mumbai, India"),
            normalize_dedup_location("Mumbai, Maharashtra, India"),
        )
        self.assertEqual(
            normalize_dedup_location("Remote-Mumbai"),
            normalize_dedup_location("Remote, Mumbai, Maharashtra, India"),
        )
        # Smaller unrecognized cities in the same state must stay distinct.
        self.assertNotEqual(
            normalize_dedup_location("Begusarai, Bihar, India"),
            normalize_dedup_location("Darbhanga, Bihar, India"),
        )
        self.assertNotEqual(
            normalize_dedup_location("Begusarai, Bihar, India"),
            normalize_dedup_location("Motihari, Bihar, India"),
        )
        self.assertNotEqual(
            normalize_dedup_location("Balangir, Odisha, India"),
            normalize_dedup_location("Koraput, Odisha, India"),
        )
        self.assertNotEqual(
            normalize_dedup_location("Hyderabad, Pakistan"),
            normalize_dedup_location("Hyderabad, Telangana, India"),
        )
        self.assertNotEqual(
            normalize_dedup_location("Mumbai, Maharashtra, India"),
            normalize_dedup_location("Pune, Maharashtra, India"),
        )
        self.assertNotEqual(
            normalize_dedup_location("Remote, Bangalore, Karnataka, India"),
            normalize_dedup_location("Bangalore, Karnataka, India"),
        )
        # F4F alias and same domain match; different cities do not.
        a = dedup_keys({"company_name": "Farmers for Forests (F4F)", "company_website": "https://farmersforforests.org", "title": "Program Manager", "location": "Pune, Maharashtra, India", "job_url": "https://example.com/1"})
        b = dedup_keys({"company_name": "F4F", "company_website": "https://f4f.org", "title": "Program Manager", "location": "Pune, Maharashtra, India", "job_url": "https://example.com/2"})
        c = dedup_keys({"company_name": "F4F", "company_website": "https://farmersforforests.org", "title": "Program Manager", "location": "Mumbai, Maharashtra, India", "job_url": "https://example.com/3"})
        d = dedup_keys({"company_name": "Unknown", "title": "Project Manager", "location": "Pune, Maharashtra, India", "job_url": "https://a.example/1"})
        e = dedup_keys({"company_name": "Unknown", "title": "Project Manager", "location": "Pune, Maharashtra, India", "job_url": "https://b.example/2"})
        self.assertTrue(a & b)
        self.assertFalse(a & c)
        self.assertFalse(d & e)


@patch.dict(os.environ, {}, clear=True)
class TransferTests(unittest.TestCase):
    def test_both_entry_points_with_real_postgrest_queries(self):
        for module, source in [
            ("level5.level5", "jobs"),
            ("Sustainability.level5_sustain", "jobs_sustain"),
        ]:
            posted = []

            def handler(request):
                params = request.url.params
                if request.method == "DELETE":
                    self.assertEqual(params["source_table"], "eq." + source)
                    self.assertTrue(
                        params.get("or") == "(is_synced.eq.false,is_synced.is.null)"
                        or (params.get("is_synced", "").lower() == "eq.true" and params.get("expiry_date", "").startswith("lt."))
                    )
                    return httpx.Response(200, json=[])
                if request.method == "POST":
                    self.assertEqual(params["on_conflict"], "job_id,source_table")
                    self.assertIn(
                        "resolution=ignore-duplicates", request.headers["Prefer"]
                    )
                    posted.extend(json.loads(request.content))
                    return httpx.Response(201, json=posted)
                if request.url.path.endswith("/" + source):
                    self.assertEqual(params["order"], "id.desc")
                    self.assertEqual(params["is_active"].lower(), "eq.true")
                    self.assertTrue(params["published_date"].startswith("gte."))
                    if "id" in params:
                        self.assertEqual(params["id"], "lt.1")
                        return httpx.Response(200, json=[])
                    return httpx.Response(
                        200,
                        json=[
                            dict(
                                id=i,
                                original_description=TEXT if i != 2 else "short",
                                title="Solar Engineer",
                                published_date="2026-12-01",
                                location="Mumbai, India",
                                job_url="https://example.org",
                                scrapes={
                                    "ats_website": {
                                        "companies": {
                                            "name": "Acme Solar",
                                            "homepage_url": "https://www.acme.example/about?utm_source=x",
                                        }
                                    }
                                },
                                companies_sustain={
                                    "company_name": "Acme Solar",
                                    "company_url": "https://www.acme.example/about?utm_source=x",
                                },
                            )
                            for i in [3, 2, 1]
                        ],
                    )
                if "source_table" not in params:
                    # Cross-table dedup index load must not filter by source_table.
                    self.assertTrue(params["published_at"].startswith("gte."))
                    return httpx.Response(200, json=[])
                if params.get("select") == "id":
                    self.assertEqual(params["source_table"], "eq." + source)
                    self.assertEqual(params["is_synced"].lower(), "eq.true")
                    return httpx.Response(200, json=[])
                self.assertEqual(params["source_table"], "eq." + source)
                return httpx.Response(200, json=[{"job_id": 1}])

            with (
                patch.dict(
                    sys.modules,
                    {"torch": MagicMock(), "sentence_transformers": MagicMock()},
                ),
                patch("supabase.create_client", return_value=client(handler)),
                patch("dotenv.load_dotenv"),
            ):
                script = importlib.import_module(module)
                with patch.object(script.enrichment, "description", return_value="ROLE\n- " + TEXT):
                    stats = script.run_pipeline()
            self.assertEqual(stats["inserted"], 1)
            self.assertEqual(posted[0]["job_id"], 3)
            self.assertEqual(posted[0]["source_table"], source)
            self.assertEqual(posted[0]["company_website"], "https://acme.example")
            self.assertNotIn("utm_source", posted[0]["company_website"])
            self.assertFalse(posted[0]["is_synced"])
            self.assertTrue(posted[0]["generated_description"].startswith("ROLE"))

    @patch("publishing.time.sleep")
    def test_read_failure_never_treated_as_empty(self, sleep):
        def handler(request):
            if request.method == "DELETE":
                return httpx.Response(200, json=[])
            raise httpx.ConnectError("offline")

        with self.assertRaises(httpx.ConnectError):
            publish(client(handler), "jobs", "*", Enrichment(), None)
        self.assertEqual(sleep.call_count, 4)

    def test_row_rejection_preserves_siblings_and_fails_run(self):
        saved = []

        def handler(request):
            if request.method == "POST":
                rows = json.loads(request.content)
                if any(r["job_id"] == 1 for r in rows):
                    return httpx.Response(
                        409,
                        json={
                            "code": "23503",
                            "message": "foreign key",
                            "details": "",
                            "hint": "",
                        },
                    )
                saved.extend(rows)
                return httpx.Response(201, json=rows)
            if request.url.path.endswith("/jobs") and "id" not in request.url.params:
                return httpx.Response(
                    200, json=[dict(id=i, original_description=TEXT) for i in [2, 1]]
                )
            return httpx.Response(200, json=[])

        with self.assertRaisesRegex(RuntimeError, "1 jobs"):
            publish(
                client(handler),
                "jobs",
                "*",
                Enrichment(),
                lambda r: dict(job_id=r["id"], generated_description="ROLE\n- " + TEXT),
            )
        self.assertEqual([r["job_id"] for r in saved], [2])

    def test_future_date_clamped_and_invalid_date_held(self):
        saved = []
        today = datetime.now(timezone.utc).date()
        future = (today + timedelta(days=5)).isoformat()

        def handler(request):
            if request.method == "POST":
                rows = json.loads(request.content)
                saved.extend(rows)
                return httpx.Response(201, json=rows)
            if request.url.path.endswith("/jobs") and "id" not in request.url.params:
                return httpx.Response(
                    200,
                    json=[
                        dict(id=2, original_description=TEXT, published_date=future),
                        dict(id=1, original_description=TEXT, published_date="bad-date"),
                    ],
                )
            return httpx.Response(200, json=[])

        stats = publish(
            client(handler),
            "jobs",
            "*",
            Enrichment(),
            lambda r: dict(
                job_id=r["id"],
                published_at=r["published_date"],
                company_name="F4F",
                title="Program Manager",
                location="Pune, Maharashtra, India",
                generated_description="ROLE\n- " + TEXT,
            ),
        )
        self.assertEqual(stats["inserted"], 1)
        self.assertEqual(stats["clamped_future_date"], 1)
        self.assertEqual(stats["held_invalid_date"], 1)
        self.assertEqual(saved[0]["published_at"], today.isoformat())

    def test_cross_table_alias_and_within_batch_dedup_preserves_distinct_cities(self):
        saved = []
        built = []
        today = datetime.now(timezone.utc).date().isoformat()

        def handler(request):
            if request.method == "POST":
                rows = json.loads(request.content)
                saved.extend(rows)
                return httpx.Response(201, json=rows)
            if request.url.path.endswith("/jobs") and "id" not in request.url.params:
                return httpx.Response(
                    200,
                    json=[
                        # Duplicate of existing jobs_sustain F4F row via company alias -> skipped before build_row.
                        dict(id=5, original_description=TEXT, company="F4F", title="Program Manager", location="Pune", job_url="https://f4f.org/pune-new"),
                        # Duplicate of existing jobs row via canonical URL -> skipped before build_row.
                        dict(id=4, original_description=TEXT, company="Other", title="Other", location="Delhi", job_url="https://example.org/existing?utm_source=x"),
                        # Pointo Hub Coordinator in Mumbai (twice in same batch -> keep first).
                        dict(id=3, original_description=TEXT, company="Pointo", title="Hub Coordinator", location="Mumbai, Maharashtra, India", job_url="https://pointo.in/1"),
                        dict(id=2, original_description=TEXT, company="Pointo Pvt. Ltd.", title="Hub Coordinator", location="Mumbai, India", job_url="https://pointo.in/2"),
                        # Same title at Pointo in Pune -> legitimate distinct city, must be kept.
                        dict(id=1, original_description=TEXT, company="Pointo", title="Hub Coordinator", location="Pune, Maharashtra, India", job_url="https://pointo.in/3"),
                    ],
                )
            if request.url.path.endswith("/jobs_uploadable_wp") and "source_table" not in request.url.params:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "source_table": "jobs_sustain",
                            "job_id": 99,
                            "company_name": "Farmers for Forests (F4F)",
                            "company_website": "https://farmersforforests.org",
                            "title": "Program Manager",
                            "location": "Pune, Maharashtra, India",
                            "job_url": "https://f4f.org/pune-old",
                        },
                        {
                            "source_table": "jobs",
                            "job_id": 98,
                            "company_name": "Solar Co",
                            "company_website": "https://solar.example",
                            "title": "Analyst",
                            "location": "Delhi, India",
                            "job_url": "https://example.org/existing",
                        },
                    ],
                )
            return httpx.Response(200, json=[])

        def build(row):
            built.append(row["id"])
            return dict(
                job_id=row["id"],
                company_name=row["company"],
                title=row["title"],
                location=row["location"],
                job_url=row["job_url"],
                published_at=today,
                generated_description="ROLE\n- " + TEXT,
            )

        stats = publish(
            client(handler),
            "jobs",
            "*",
            Enrichment(),
            build,
            extract_meta=lambda r: dict(
                company_name=r["company"],
                title=r["title"],
                location=r["location"],
                job_url=r["job_url"],
            ),
        )
        self.assertEqual([r["job_id"] for r in saved], [3, 1])
        self.assertEqual(built, [3, 1])
        self.assertEqual(stats["duplicate"], 3)

    def test_department_falls_back_to_title_when_department_unclassified(self):
        for module in ("level5.level5", "Sustainability.level5_sustain"):
            with (
                patch.dict(
                    sys.modules,
                    {"torch": MagicMock(), "sentence_transformers": MagicMock()},
                ),
                patch("supabase.create_client", return_value=MagicMock()),
                patch("dotenv.load_dotenv"),
            ):
                script = importlib.import_module(module)
                with patch.object(
                    script,
                    "classify_department",
                    side_effect=lambda text: (
                        ("Unclassified", "low_confidence", 0.25)
                        if text == "Growth"
                        else ("Renewable Energy & Solar", "keyword", None)
                        if "Solar" in text
                        else ("Unclassified", "low_confidence", 0.20)
                    ),
                ):
                    result = script.classify_job_department(
                        {"department": "Growth", "title": "Solar Design Engineer"}
                    )
                self.assertEqual(
                    result,
                    ("Renewable Energy & Solar", "keyword", "title", None),
                )

    def test_security_role_department_and_pv_finance_guards(self):
        with (
            patch.dict(
                sys.modules,
                {"torch": MagicMock(), "sentence_transformers": MagicMock()},
            ),
            patch("supabase.create_client", return_value=MagicMock()),
            patch("dotenv.load_dotenv"),
        ):
            l5 = importlib.import_module("level5.level5")
            l5s = importlib.import_module("Sustainability.level5_sustain")
            self.assertEqual(
                l5.classify_job_department(
                    {"department": "Security Operations", "title": "Senior Security Analyst"}
                )[0],
                "IT & Systems",
            )
            self.assertEqual(
                l5.classify_job_department(
                    {"department": "Operations", "title": "Security Operations Analyst"}
                )[0],
                "IT & Systems",
            )
            self.assertEqual(
                l5.classify_job_department(
                    {"department": "Operations", "title": "Warehouse Operations Manager"}
                )[0],
                "Operations & Supply Chain",
            )
            self.assertEqual(
                l5s.classify_job_department(
                    {"department": "PV Finance", "title": "Branch Manager"}
                )[0],
                "Unclassified",
            )
            self.assertEqual(
                l5s.classify_job_department(
                    {"department": "PV Finance", "title": "Solar PV Finance Analyst"}
                )[0],
                "Solar & Distributed Energy",
            )
            self.assertEqual(
                l5s.classify_job_department(
                    {"department": "PV", "title": "Collections Manager - PV"}
                )[0],
                "Unclassified",
            )
            self.assertEqual(
                l5s.classify_job_department(
                    {"department": "PV", "title": "PV Design Engineer"}
                )[0],
                "Solar & Distributed Energy",
            )

    def test_publish_per_tenant_circuit_breaker_preserves_healthy_host(self):
        today = datetime.now(timezone.utc).date().isoformat()
        bad_urls = [
            f"https://hanging.zohorecruit.in/jobs/Careers/{1234567890100 + i}/Role"
            for i in range(4)
        ]
        good_url = "https://healthy.zohorecruit.in/jobs/Careers/9876543210123/Role"
        jobs = [
            dict(id=i + 1, original_description=TEXT, published_date=today, job_url=u)
            for i, u in enumerate(bad_urls + [good_url])
        ]
        checked = []

        def fake_status(url):
            checked.append(url)
            return "unknown" if "hanging." in url else "listed"

        def handler(request):
            if request.method == "POST":
                rows = json.loads(request.content)
                return httpx.Response(201, json=rows)
            if request.url.path.endswith("/jobs") and "id" not in request.url.params:
                return httpx.Response(200, json=jobs)
            return httpx.Response(200, json=[])

        with patch("publishing.listing_status", side_effect=fake_status):
            stats = publish(
                client(handler),
                "jobs",
                "*",
                Enrichment(),
                lambda r: dict(
                    job_id=r["id"],
                    published_at=r["published_date"],
                    job_url=r["job_url"],
                    generated_description="ROLE\n- " + TEXT,
                ),
            )
        self.assertEqual(checked.count(bad_urls[0]), 1)
        self.assertEqual(sum("hanging." in u for u in checked), 2)
        self.assertIn(good_url, checked)
        self.assertEqual(stats["confirmed_listed"], 1)

    def test_standardize_meta_skips_duplicate_and_filtered_before_description(self):
        today = datetime.now(timezone.utc).date().isoformat()
        existing = [
            dict(
                source_table="jobs",
                job_id=100,
                company_name="Acme Energy",
                company_website="https://acme.example",
                title="Solar Engineer",
                location="Bangalore, Karnataka, India",
                job_url="https://acme.example/jobs/100",
            )
        ]
        jobs = [
            dict(
                id=101,
                company_name="Acme Energy",
                company_website="https://acme.example",
                title="Solar Engineer",
                location="Bengaluru Urban (Hybrid), 560001",
                job_url="https://acme.example/jobs/101",
                original_description=TEXT,
                published_date=today,
            ),
            dict(
                id=102,
                company_name="Acme Energy",
                company_website="https://acme.example",
                title="Wind Analyst",
                location="Berlin, Germany",
                job_url="https://acme.example/jobs/102",
                original_description=TEXT,
                published_date=today,
            ),
        ]

        def handler(request):
            if request.url.path.endswith("/jobs_uploadable_wp") and "job_id" in request.url.params.get("select", ""):
                return httpx.Response(200, json=existing if "source_table,job_id" in request.url.params.get("select", "") else [])
            if request.url.path.endswith("/jobs") and "id" not in request.url.params:
                return httpx.Response(200, json=jobs)
            return httpx.Response(200, json=[])

        desc_calls = []

        def build_row(row):
            desc_calls.append(row["id"])
            return dict(
                job_id=row["id"],
                published_at=row["published_date"],
                job_url=row["job_url"],
                generated_description="ROLE\n- " + TEXT,
            )

        def std_meta(row):
            if row["id"] == 102:
                return None
            return dict(
                company_name=row["company_name"],
                company_website=row["company_website"],
                title=row["title"],
                location="Bangalore, Karnataka, India",
                job_url=row["job_url"],
            )

        stats = publish(
            client(handler),
            "jobs",
            "*",
            Enrichment(),
            build_row,
            extract_meta=lambda r: dict(
                company_name=r["company_name"],
                company_website=r["company_website"],
                title=r["title"],
                location=r["location"],
                job_url=r["job_url"],
            ),
            standardize_meta=std_meta,
        )
        self.assertEqual(desc_calls, [])
        self.assertEqual(stats["duplicate"], 1)
        self.assertEqual(stats["location_filtered"], 1)

    def test_level5_standardize_dedup_meta_caches_location(self):
        with (
            patch.dict(
                sys.modules,
                {"torch": MagicMock(), "sentence_transformers": MagicMock()},
            ),
            patch("supabase.create_client", return_value=MagicMock()),
            patch("dotenv.load_dotenv"),
        ):
            l5 = importlib.import_module("level5.level5")
            l5s = importlib.import_module("Sustainability.level5_sustain")
            l5.LOCATION_CACHE.clear()
            l5s.LOCATION_CACHE.clear()
            l5s.INDIA_LOCATION_CACHE.clear()
            row = {
                "id": 1,
                "title": "Solar Engineer",
                "location": "Special Campus Plot 42",
                "job_url": "https://acme.example/jobs/1",
                "original_description": TEXT,
                "published_date": datetime.now(timezone.utc).date().isoformat(),
                "scrapes": {"ats_website": {"companies": {"name": "Acme", "homepage_url": "https://acme.example"}}},
                "companies_sustain": {"company_name": "Acme", "company_url": "https://acme.example"},
            }
            with (
                patch.object(l5.enrichment, "complete", return_value="Bangalore, Karnataka, India") as l5_complete,
                patch.object(l5.enrichment, "description", return_value="ROLE\n- " + TEXT),
            ):
                meta = l5.standardize_dedup_meta(row)
                obj = l5.build_row(row)
                self.assertEqual(meta["location"], "Bangalore, Karnataka, India")
                self.assertEqual(obj["location"], "Bangalore, Karnataka, India")
                self.assertEqual(l5_complete.call_count, 1)

            foreign_row = dict(row, location="Berlin, Germany")

            def _fake_sustain_complete(prompt, system=None):
                return "True" if system == "Return ONLY True or False." else "Bangalore, Karnataka, India"

            with (
                patch.object(l5s.enrichment, "complete", side_effect=_fake_sustain_complete) as l5s_complete,
                patch.object(l5s.enrichment, "description", return_value="ROLE\n- " + TEXT),
            ):
                self.assertIsNone(l5s.standardize_dedup_meta(foreign_row))
                meta_s = l5s.standardize_dedup_meta(row)
                obj_s = l5s.build_row(row)
                self.assertEqual(meta_s["location"], "Bangalore, Karnataka, India")
                self.assertEqual(obj_s["location"], "Bangalore, Karnataka, India")
                self.assertEqual(l5s_complete.call_count, 2)

    def test_gemini_fallback_on_groq_429_and_non_aiza_key(self):
        import requests

        fake_resp = MagicMock(status_code=200)
        fake_resp.json.return_value = {
            "choices": [{"finish_reason": "stop", "message": {"content": "google ok"}}]
        }
        non_aiza_key = "AQ." + "x" * 50
        self.assertEqual(len(non_aiza_key), 53)
        with (
            patch.dict("os.environ", {"API_KEY1": "gsk_test", "GEMINI_API_KEY": non_aiza_key}, clear=True),
            patch("publishing.Groq") as groq,
            patch("publishing.requests.post", return_value=fake_resp) as post,
        ):
            err = Exception("rate limited")
            err.status_code = 429
            err.response = MagicMock(headers={"retry-after": "60"})
            groq.return_value.chat.completions.create.side_effect = [err, err]
            svc = Enrichment()
            self.assertEqual(svc.complete("hello", track_description=True), "google ok")
            self.assertEqual(svc.model, "gemma-4-26b-a4b-it")
            self.assertEqual(post.call_args.kwargs["json"]["reasoning_effort"], "none")
            self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], f"Bearer {non_aiza_key}")
            self.assertFalse(post.call_args.kwargs["allow_redirects"])

        for retryable in (429, 503, "timeout"):
            first = (
                requests.Timeout("slow")
                if retryable == "timeout"
                else MagicMock(status_code=retryable, headers={"retry-after": "60"})
            )
            with (
                patch.dict("os.environ", {"GEMINI_API_KEY": non_aiza_key}, clear=True),
                patch("publishing.requests.post", side_effect=[first, fake_resp]) as post,
            ):
                svc = Enrichment()
                self.assertEqual(svc.complete("hello", track_description=True), "google ok")
                self.assertEqual(svc.model, "gemini-3.5-flash-lite")
                self.assertEqual(post.call_args_list[0].kwargs["json"]["reasoning_effort"], "none")
                self.assertNotIn("reasoning_effort", post.call_args_list[1].kwargs["json"])

        for non_retryable in (400, 401, 403, 404):
            with (
                patch.dict("os.environ", {"GEMINI_API_KEY": non_aiza_key}, clear=True),
                patch("publishing.requests.post", return_value=MagicMock(status_code=non_retryable, headers={})) as post,
            ):
                svc = Enrichment()
                self.assertIsNone(svc.complete("hello", track_description=True))
                self.assertEqual(post.call_count, 1)
                if non_retryable == 404:
                    self.assertIsNone(svc.complete("hello", track_description=True))
                    self.assertEqual(post.call_count, 1)

    def test_domain_hygiene_legal_suffixes_remote_dedup_and_row_isolation(self):
        from level3.level3 import ATS_CONFIG

        for cfg in ATS_CONFIG.values():
            for domain in cfg["domains"]:
                self.assertIn(domain, _NON_COMPANY_HOST_SUFFIXES, msg=f"Missing ATS host {domain}")
        self.assertIsNone(clean_company_website("https://acme.icims.com/jobs"))
        self.assertIsNone(clean_company_website("https://acme.zohorecruit.eu/jobs"))
        self.assertEqual(clean_company_website("https://www.acme.example/home?ref=x"), "https://acme.example")

        for raw, expected in [
            ("SolarCo GmbH", "solarco"),
            ("Nordic Wind AB", "nordic wind"),
            ("Fjord Energy AS", "fjord energy"),
            ("GreenTech ApS", "greentech"),
            ("Clean Oy", "clean"),
            ("Eco B.V.", "eco"),
            ("Eco N.V.", "eco"),
            ("Iberia S.A.", "iberia"),
            ("Madrid S.L.", "madrid"),
            ("Roma S.r.l.", "roma"),
            ("Paris SARL", "paris"),
            ("Lyon SAS", "lyon"),
            ("Aussie Pty. Ltd.", "aussie"),
            ("UK Grid Plc", "uk grid"),
            ("Atlas", "atlas"),
        ]:
            self.assertIn(expected, company_aliases(raw), msg=raw)

        remote_job = dedup_keys({
            "company_name": "Acme GmbH",
            "company_website": "https://acme.example",
            "title": "Solar Engineer",
            "location": "Remote, Bangalore, Karnataka, India",
            "job_url": "https://acme.example/1",
        })
        onsite_job = dedup_keys({
            "company_name": "Acme",
            "company_website": "https://acme.example",
            "title": "Solar Engineer",
            "location": "Bangalore, Karnataka, India",
            "job_url": "https://acme.example/2",
        })
        self.assertTrue(remote_job & onsite_job)

        saved = []
        today = datetime.now(timezone.utc).date().isoformat()

        def handler(request):
            if request.method == "POST":
                rows = json.loads(request.content)
                saved.extend(rows)
                return httpx.Response(201, json=rows)
            if request.url.path.endswith("/jobs") and "id" not in request.url.params:
                return httpx.Response(200, json=[
                    dict(id=3, company_name="Unknown", original_description=TEXT, published_date=today),
                    dict(id=2, company_name="BoomCo", original_description=TEXT, published_date=today),
                    dict(id=1, company_name="GoodCo", original_description=TEXT, published_date=today),
                ])
            return httpx.Response(200, json=[])

        def build(row):
            if row["id"] == 2:
                raise ValueError("malformed row")
            return dict(job_id=row["id"], company_name=row["company_name"], published_at=today, generated_description="ROLE\n- " + TEXT)

        stats = publish(
            client(handler), "jobs", "*", Enrichment(), build,
            extract_meta=lambda r: {"company_name": r["company_name"]},
        )
        self.assertEqual([r["job_id"] for r in saved], [1])
        self.assertEqual(stats["missing_company"], 1)
        self.assertEqual(stats["row_error"], 1)

        with (
            patch.dict(sys.modules, {"torch": MagicMock(), "sentence_transformers": MagicMock()}),
            patch("supabase.create_client", return_value=MagicMock()),
            patch("dotenv.load_dotenv"),
        ):
            l5 = importlib.import_module("level5.level5")
            l5.LOCATION_CACHE.clear()
            self.assertEqual(
                l5.classify_job_department({"department": "", "title": "VP of Carbon Accounting"})[0],
                "Environmental, ESG & Sustainability",
            )
            self.assertEqual(
                l5.classify_job_department({"department": "", "title": "CSRD Reporting Lead"})[0],
                "Environmental, ESG & Sustainability",
            )
            row = {"id": 99, "title": "Solar Engineer", "location": "Mystery Town", "original_description": TEXT,
                   "published_date": today,
                   "scrapes": {"ats_website": {"companies": {"name": "Acme", "homepage_url": "https://acme.example"}}}}
            with (
                patch.object(l5.enrichment, "complete", return_value=None) as comp,
                patch.object(l5.enrichment, "description", return_value="ROLE\n- " + TEXT),
            ):
                l5.standardize_dedup_meta(row)
                l5.build_row(row)
                self.assertEqual(comp.call_count, 1)

    def test_publish_skips_gone_and_persists_terminal_skip_reason_gracefully(self):
        today = datetime.now(timezone.utc).date().isoformat()
        patches = []
        built = []

        jobs = [
            dict(id=6, original_description=TEXT, published_date=today, job_url="https://jobs.smartrecruiters.com/Acme/1234567890123-designer", location="Mumbai, India", publish_skip_reason=None),
            dict(id=5, original_description=TEXT, published_date=today, job_url="https://acme.example/5", location="Berlin, Germany", publish_skip_reason="non_english"),
            dict(id=4, original_description=None, published_date=today, job_url="https://acme.example/4", location="Mumbai, India", publish_skip_reason=None),
            dict(id=3, original_description="too short", published_date=today, job_url="https://acme.example/3", location="Mumbai, India", publish_skip_reason=None),
            dict(id=2, original_description=TEXT, published_date=today, job_url="https://acme.example/2", location="Berlin, Germany", publish_skip_reason=None),
            dict(id=1, original_description=TEXT, published_date=today, job_url="https://acme.zohorecruit.in/jobs/Careers/1234567890123/Role", location="Mumbai, India", publish_skip_reason=None),
        ]

        def handler(request):
            if request.method == "PATCH":
                patches.append((request.url.params.get("id"), json.loads(request.content)))
                return httpx.Response(200, json=[])
            if request.url.path.endswith("/jobs_sustain") and "id" not in request.url.params:
                return httpx.Response(200, json=jobs)
            return httpx.Response(200, json=[])

        with patch("publishing.listing_status", return_value="gone"):
            stats = publish(
                client(handler),
                "jobs_sustain",
                "*",
                Enrichment(),
                lambda r: built.append(r["id"]) or {},
            )
        self.assertEqual(built, [])
        self.assertEqual(stats["skipped_cached"], 1)
        self.assertEqual(stats["closed"], 2)
        self.assertEqual(stats["short"], 2)
        self.assertEqual(stats["location_filtered"], 1)
        self.assertEqual(
            sorted(patches),
            [
                ("in.(2)", {"publish_skip_reason": "location_filtered"}),
                ("in.(3)", {"publish_skip_reason": "short"}),
            ],
        )

        # Missing DB column (42703) disables skip persistence without failing the run.
        patch_calls = []

        def missing_col_handler(request):
            if request.method == "PATCH":
                patch_calls.append(1)
                return httpx.Response(
                    400,
                    json={"code": "42703", "message": "column does not exist", "details": "", "hint": ""},
                )
            if request.url.path.endswith("/jobs_sustain") and "id" not in request.url.params:
                return httpx.Response(200, json=[jobs[-3]])
            return httpx.Response(200, json=[])

        stats_no_col = publish(
            client(missing_col_handler),
            "jobs_sustain",
            "*",
            Enrichment(),
            lambda r: {},
        )
        self.assertEqual(stats_no_col["short"], 1)
        self.assertEqual(len(patch_calls), 1)

    def test_employer_deadline_is_carried_and_expired_jobs_do_not_consume_a_description(self):
        from datetime import timedelta
        today = datetime.now(timezone.utc).date()
        jobs = [dict(id=i, original_description=TEXT, published_date=today.isoformat(),
                     application_deadline=(today + timedelta(days=delta)).isoformat(),
                     job_url=f"https://careers.renew.com/job/test/{i}/")
                for i, delta in [(2, -1), (1, 2)]]
        posted = []
        built = []

        def handler(request):
            if request.method == "POST":
                posted.extend(json.loads(request.content))
                return httpx.Response(201, json=posted)
            if request.url.path.endswith("/jobs") and "id" not in request.url.params:
                return httpx.Response(200, json=jobs)
            return httpx.Response(200, json=[])

        def build(r):
            built.append(r["id"])
            return dict(job_id=r["id"], source_table="jobs", job_url=r["job_url"],
                        published_at=r["published_date"], generated_description="ROLE\n- " + TEXT)

        stats = publish(client(handler), "jobs", "*", Enrichment(), build)
        self.assertEqual(built, [1])
        self.assertEqual(stats["deadline_passed"], 1)
        self.assertEqual(posted[0]["application_deadline"], jobs[1]["application_deadline"])
