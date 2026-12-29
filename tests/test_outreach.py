"""End-to-end checks for the jobs a board operator can actually act on."""

import unittest
from datetime import datetime, timezone

import contact_enrichment as ce


NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
DOMAIN = "northgrid.io"


def listing(job_id=1, **changes):
    return {
        "source_table": "jobs", "job_id": job_id, "company_name": "NorthGrid",
        "company_website": f"https://{DOMAIN}", "department": "Engineering",
        "title": "Grid Engineer", "job_url": f"https://{DOMAIN}/jobs/{job_id}",
        "published_at": "2026-12-18", "expiry_date": "2027-03-18", "is_synced": True,
        **changes,
    }


def cached(size=60, **changes):
    return {
        "domain": DOMAIN, "company_name": "NorthGrid", "employee_count": size,
        "enriched_at": NOW.isoformat(), "headcount_source": "apollo", "mx_valid": True,
        **changes,
    }


def snapshot(jobs, descriptions=None, company=None, **kwargs):
    return ce.enrich_from_snapshot(
        jobs, raw_descs=descriptions, existing=[company or cached()], now=NOW,
        skip_wikidata=True, skip_site_crawl=True, **kwargs,
    )


class LiveBoardTests(unittest.TestCase):
    def test_default_includes_all_published_jobs_through_expiry_inclusive(self):
        jobs = [
            listing(1, published_at="2026-09-30", expiry_date="2026-12-29"),
            listing(2, expiry_date=None), listing(3, is_synced=False),
            listing(4, expiry_date="2026-12-28"), listing(5, published_at="2026-12-30"),
            listing(6, is_synced=None),
        ]
        _, _, summary = snapshot(jobs)
        self.assertEqual(summary["live_jobs"], 2)
        self.assertEqual(snapshot(jobs, days=30)[2]["live_jobs"], 1)
        self.assertEqual(ce.parse_args([]).days, 0)


class RoutingTests(unittest.TestCase):
    def test_same_id_in_different_sources_keeps_each_postings_manager_on_cache_hits(self):
        jobs = [listing(), listing(source_table="jobs_sustain", department="Sales"), listing(2)]
        raw = {
            ("jobs", 1): ("Recruiter: Omar Khan, omar@northgrid.io\n"
                          "Hiring Manager: Maya Sen <maya@northgrid.io>"),
            ("jobs_sustain", 1): ("<p>Reports directly to <b>Alex Wu</b>, Head of Sales. "
                                  '<a href="mailto:alex@northgrid.io">Email Alex</a></p>'),
        }
        company = cached(primary_name="Omar Khan", primary_title="Recruiter",
                         primary_email="omar@northgrid.io", primary_email_verified="verified")
        _, rows, summary = snapshot(jobs, raw, company=company)
        self.assertEqual(len(rows), 3)
        outcomes = {(r["source_table"], r["job_id"]): r["outreach"] for r in rows}
        self.assertEqual(outcomes[("jobs", 1)]["primary_email"], "maya@northgrid.io")
        self.assertEqual(outcomes[("jobs", 1)]["primary_name"], "Maya Sen")
        self.assertEqual(outcomes[("jobs_sustain", 1)]["primary_email"], "alex@northgrid.io")
        self.assertEqual(outcomes[("jobs_sustain", 1)]["primary_name"], "Alex Wu")
        self.assertIsNone(outcomes[("jobs", 2)]["primary_email"])
        self.assertEqual(summary["jobs_with_target_email"], 2)
        self.assertEqual(summary["jobs_needing_research"], 1)

    def test_founder_outranks_hr_and_executives_even_on_an_old_cache_row(self):
        raw = {("jobs", 1): "Hiring manager: Maya Sen, maya@northgrid.io"}
        company = cached(
            29, primary_name="Dev Malik", primary_title="CEO",
            primary_email="dev.patel@northgrid.io", primary_email_verified="verified",
            alt_contacts=[
                {"name": "Former Founder", "title": "Former Co-founder", "email": "old@northgrid.io"},
                {"name": "Una Rao", "title": "Co-Founder & CTO", "email": "una@northgrid.io",
                 "email_status": "verified", "provider": "apollo"},
            ],
        )
        _, rows, _ = snapshot([listing()], raw, company=company)
        pick = rows[0]["outreach"]
        self.assertEqual((pick["target_role"], pick["primary_email"]), ("founder", "una@northgrid.io"))
        self.assertEqual((pick["source_provider"], pick["confidence"]), ("apollo", "high"))
        company["employee_count"] = 30
        pick = snapshot([listing()], raw, company=company)[1][0]["outreach"]
        self.assertEqual((pick["target_role"], pick["primary_email"]), ("hiring_manager", "maya@northgrid.io"))

    def test_postgres_cache_timestamp_and_offline_run_keep_founder(self):
        company = cached(8, enriched_at="2026-12-28 14:58:54.49157+00", primary_name="Dev Patel",
                         primary_title="Founder", primary_email="dev.patel@northgrid.io",
                         primary_email_verified="verified")
        _, rows, summary = snapshot([listing()], company=company)
        self.assertEqual(summary["companies_processed"], 0)
        self.assertEqual(rows[0]["outreach"]["primary_email"], "dev.patel@northgrid.io")

    def test_only_job_scoped_managers_are_matches_department_leads_need_review(self):
        company = cached(
            primary_title="VP Sales", primary_email="anya@northgrid.io", primary_name="Anya Sher",
            primary_email_verified="verified", source_provider="apollo",
            alt_contacts=[
                {"title": "Technical Recruiter", "name": "Jo Lin", "email": "jo@northgrid.io",
                 "email_status": "verified", "provider": "apollo"},
                {"title": "Head of Engineering", "name": "Sam Lee", "email": "sam@northgrid.io",
                 "email_status": "verified", "provider": "hunter"},
                {"title": "Hiring Contact (JD)", "name": "Ana Day", "email": "ana@northgrid.io",
                 "email_status": "mx_valid", "provider": "jd_consensus"},
            ],
        )
        jobs = [listing(), listing(2, department="Sales & Business Development"),
                listing(3, department="IT & Systems"), listing(4, department="Engineering")]
        raw = {("jobs", 4): "Questions about the role: Alba Ruiz, Section Manager, alba@northgrid.io"}
        _, rows, summary = snapshot(jobs, raw, company=company)
        self.assertEqual([row["outreach"]["review_email"] for row in rows],
                         ["sam@northgrid.io", "anya@northgrid.io", None, "alba@northgrid.io"])
        self.assertEqual(rows[0]["outreach"]["match_status"], "department_lead")
        self.assertEqual(rows[3]["outreach"]["match_status"], "job_lead")
        self.assertEqual(summary["jobs_with_target_email"], 0)
        self.assertTrue(all(not r["outreach"]["primary_email"] for r in rows))

    def test_ambiguous_or_foreign_addresses_never_become_a_direct_match(self):
        texts = [
            "Hiring Manager: Lee Walker, lee@northgrid.co",
            "Hiring Manager: Lee Walker, lee@gmail.com",
            "Hiring Manager: Lee Walker, jobs@northgrid.io",
            "Hiring Manager: Lee Walker, lee..walker@northgrid.io",
            "Our hiring manager will interview you. Contact Jo Lin, jo@northgrid.io",
            "Hiring manager: Maya Sen. For accommodations, email maria@northgrid.io",
            "Hiring manager: Maya Sen\nRecruiter: Jo Lin\njo@northgrid.io",
            'Hiring Manager: Maya Sen. <p>Accessibility <a href="mailto:lee@northgrid.io">email</a></p>',
            "Hiring Manager: Maya Sen, TA contact Jo Lin, jo@northgrid.io",
            "Hiring manager: Maya Sen, hiring.manager@northgrid.io",
            "You will report to Maya Sen. Apply to jo@northgrid.io.",
        ]
        _, rows, _ = snapshot([listing(n) for n in range(len(texts))],
                              {("jobs", i): t for i, t in enumerate(texts)})
        for text, row in zip(texts, rows):
            with self.subTest(text=text):
                self.assertFalse(row["outreach"]["primary_email"])

    def test_unconfirmed_size_or_failed_email_check_is_a_gap(self):
        raw = {("jobs", 1): "Hiring Manager: Maya Sen, maya@northgrid.io"}
        for company, reason in [
            (cached(None), "missing_headcount"),
            (cached(40, mx_valid=False), "missing_contact"),
            (cached(40, mx_valid=None), "verify_email"),
        ]:
            with self.subTest(reason=reason):
                _, rows, stats = snapshot([listing()], raw, company=company)
                self.assertEqual(rows[0]["outreach"]["match_status"], reason)
                self.assertEqual(stats["jobs_with_target_email"], 0)


class SizeEvidenceTests(unittest.TestCase):
    def test_cross_threshold_estimates_are_unresolved(self):
        for text in ("Company size: 11-50", "11–50 employees", "We have 20+ employees",
                     "More than 25 employees", "Company size: 20 to 40"):
            with self.subTest(text=text):
                self.assertIsNone(ce.extract_headcount_from_text(text))
        self.assertEqual(ce.extract_headcount_from_text("Company size: 10–20"), 15)
        self.assertEqual(ce.extract_headcount_from_text("Company size: 1001"), 1001)
        self.assertEqual(ce.extract_headcount_from_text("500+ employees worldwide"), 500)
        site = ce.parse_jsonld_and_meta(
            '<script type="application/ld+json">{"@type": "Organization",'
            '"numberOfEmployees":{"minValue": 11, "maxValue": 50}}</script>')
        self.assertIsNone(site["employee_count"])
        for invalid in (True, -2, 29.7, "11-50"):
            with self.subTest(invalid=invalid):
                self.assertEqual(ce.classify_size(invalid)[1], "unknown")


class NamedManagerTests(unittest.TestCase):
    def test_full_name_can_link_a_manager_to_their_own_verified_work_address(self):
        raw = {("jobs", 1): "Your hiring manager: Sita Kapoor, Head of IT",
               ("jobs", 2): "Your hiring manager: Sita Rao, Head of IT",
               ("jobs", 3): "For applications, contact Sita Kapoor."}
        company = cached(primary_name="Sita Kapoor", primary_title="Head of IT",
                         primary_email="sita@northgrid.io", primary_email_verified="verified",
                         source_provider="apollo")
        _, rows, summary = snapshot([listing(i) for i in range(1, 4)], raw, company=company)
        self.assertEqual([r["outreach"]["primary_email"] for r in rows],
                         ["sita@northgrid.io", None, None])
        self.assertEqual(summary["jobs_with_target_email"], 1)
        self.assertIn("Sita Kapoor", rows[0]["outreach"]["match_evidence"])

    def test_swedish_recruiter_and_manager_are_distinct_and_outreach_limits_survive(self):
        text = ("Frågor om rekryteringsprocessen: Linnea Holm, linnea@northgrid.io\n"
                "Har du frågor om tjänsten, kontakta rekryterande chef\nLars Dahl\n"
                "lars@northgrid.io\nVi undanber oss direktkontakt med bemanningsbolag.")
        row = snapshot([listing()], {("jobs", 1): text})[1][0]["outreach"]
        self.assertEqual((row["primary_name"], row["primary_email"]), ("Lars Dahl", "lars@northgrid.io"))
        self.assertTrue(row["restricted"])


class ProviderTests(unittest.TestCase):
    def test_even_a_company_lookup_needs_budget_and_a_failed_ledger_cannot_reset_it(self):
        from unittest.mock import MagicMock
        for db in (None, MagicMock()):
            with self.subTest(ledger="error" if db else "empty"):
                if db:
                    db.table.side_effect = ConnectionError("no ledger")
                credits = ce.CreditTracker(db=db, limits={"apollo": 10 if db else 0})
                credits.load()
                session = MagicMock()
                session.get.return_value.status_code = 200
                session.get.return_value.json.return_value = {"is_logged_in": True}
                ce.ApolloProvider("test", credits, session).enrich(DOMAIN, "unknown")
                paid_calls = [c for c in session.get.call_args_list if "organizations/enrich" in c.args[0]]
                self.assertFalse(paid_calls)
                self.assertFalse(session.post.called)

    def test_apollo_uses_the_open_department_and_pays_only_for_a_possible_manager(self):
        from unittest.mock import MagicMock
        session = MagicMock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = {"is_logged_in": True}
        search = MagicMock(status_code=200)
        search.json.return_value = {"people": [
            {"id": "1", "title": "Recruiter", "has_email": True},
            {"id": "2", "title": "Head of Sales", "has_email": True},
            {"id": "3", "title": "Engineering Manager", "has_email": False},
            {"id": "4", "first_name": "Maya", "title": "Head of Engineering", "has_email": True},
        ]}
        match = MagicMock(status_code=200)
        match.json.return_value = {"person": {
            "id": "4", "name": "Maya Sen", "title": "Head of Engineering",
            "email_status": "verified", "email": "maya@northgrid.io",
            "organization": {"primary_domain": DOMAIN},
        }}
        session.post.side_effect = [search, match]
        tracker = ce.CreditTracker(limits={"apollo": 1})
        provider = ce.ApolloProvider("fake", tracker, session)
        company = ce.enrich_company(
            DOMAIN, {**listing(), "jobs_30d": 1, "departments": {"Engineering"}},
            provider, None, None, precomputed_mx=(True, "Zoho"),
            precomputed_site={"employee_count": 51, "headcount_source": "jsonld"},
            precomputed_wikidata={}, jd_candidates=[
                {"email": "jo@northgrid.io", "name": "Jo Lin", "title": "Recruiter",
                 "provider": "jd_consensus"},
            ],
        )
        self.assertEqual(company["primary_email"], "maya@northgrid.io")
        self.assertEqual(company["primary_name"], "Maya Sen")
        query, reveal = [c.kwargs["json"] for c in session.post.call_args_list]
        self.assertIn("Engineering Manager", query["person_titles"])
        self.assertFalse(any("Recruit" in title for title in query["person_titles"]))
        self.assertEqual(reveal["id"], "4")
        self.assertFalse(reveal["reveal_personal_emails"])
        self.assertEqual(tracker.run_spend["apollo"], 1)

    def test_snov_v2_polls_metadata_then_searches_and_reveals_a_matching_prospect(self):
        from unittest.mock import MagicMock
        def response(payload):
            r = MagicMock(status_code=200)
            r.json.return_value = payload
            return r
        session = MagicMock()
        session.post.side_effect = [
            response({"access_token": "not-a-real-token"}),
            response({"meta": {"task_hash": "info-1"}}),
            response({"meta": {"task_hash": "prospects-1"}}),
            response({"meta": {"task_hash": "emails-1"}}),
        ]
        start = "https://api.snov.io/v2/domain-search/prospects/search-emails/start/"
        session.get.side_effect = [
            response({"status": "completed", "data": {"size": "1-10"}}),
            response({"status": "completed", "data": [
                {"first_name": "Not", "last_name": "Us", "position": "Recruiter",
                 "search_emails_start": start + "bad"},
                {"first_name": "Maya", "last_name": "Das", "position": "Co-Founder",
                 "search_emails_start": start + "abc123"},
            ]}),
            response({"status": "completed", "data": {"emails": [
                {"email": "maya@northgrid.io", "smtp_status": "valid"},
            ]}}),
        ]
        tracker = ce.CreditTracker(limits={"snov": 3})
        count, people = ce.SnovProvider("test", "test", tracker, session).enrich(DOMAIN)
        self.assertEqual(ce.classify_size(count)[1], "founder")
        self.assertEqual([(p["name"], p["email"]) for p in people], [("Maya Das", "maya@northgrid.io")])
        self.assertEqual(session.post.call_args.args[0], start + "abc123")
        self.assertEqual(tracker.run_spend["snov"], 3)

    def test_hunter_rejection_removes_the_address_and_reopens_discovery(self):
        from unittest.mock import MagicMock
        bad, good = "former@northgrid.io", "ian.rao@northgrid.io"
        session = MagicMock()
        verify = MagicMock(status_code=200)
        verify.json.return_value = {"data": {"status": "invalid"}}
        lookup = MagicMock(status_code=200)
        lookup.json.return_value = {"data": {"emails": [{
            "value": good, "position": "Co-founder", "first_name": "Ian", "last_name": "Rao",
            "verification": {"status": "valid"},
        }]}}
        session.get.side_effect = [verify, lookup]
        tracker = ce.CreditTracker(limits={"hunter": 1.5})
        hunter = ce.HunterProvider("fake", tracker, session)
        row = ce.enrich_company(
            DOMAIN, {**listing(), "jobs_30d": 1, "departments": set()},
            None, hunter, None, precomputed_mx=(True, "Zoho"),
            precomputed_site={"employee_count": 7, "headcount_source": "jsonld", "people": [
                {"name": "Anya Sen", "title": "Founder", "email": bad, "provider": "site_crawl"},
            ]}, precomputed_wikidata={},
        )
        self.assertEqual((row["primary_email"], row["primary_email_verified"]), (good, "verified"))
        self.assertNotIn(bad, [a["email"] for a in row["alt_contacts"]])
        self.assertEqual(tracker.run_spend["hunter"], 1.5)


class CacheAndCostTests(unittest.TestCase):
    def test_founder_comes_from_listing_when_discovery_is_offline(self):
        jobs = [listing(company_description="We are a team of 12 people building solar homes."), listing(2)]
        raw = {
            ("jobs", 1): "Co-founder: Anu Kumar, anu@northgrid.io",
            ("jobs", 2): "You will lead a team of 60 people. Recruiter: Eli Wall, eli@northgrid.io",
        }
        from unittest.mock import patch
        with patch.object(ce, "check_mx_details", return_value=(True, "Zoho", [])):
            companies, rows, _ = ce.enrich_from_snapshot(
                jobs, raw_descs=raw, now=NOW, skip_wikidata=True, skip_site_crawl=True,
            )
        self.assertEqual(companies[0]["employee_count"], 12)
        self.assertEqual(companies[0]["headcount_source"], "company_description")
        self.assertEqual([r["outreach"]["primary_email"] for r in rows], ["anu@northgrid.io"] * 2)

    def test_added_department_can_trigger_discovery_without_erasing_prior_manager(self):
        from unittest.mock import MagicMock, patch
        company = cached(60, primary_name="Ian Rao", primary_title="Head of Sales",
                         primary_email_verified="verified", primary_email="ian@northgrid.io",
                         discovery={"departments": ["Sales"], "version": 3})
        apollo = MagicMock(disabled=False)
        apollo.enrich.return_value = (None, None, [{
            "email": "anya@northgrid.io", "name": "Anya Sen", "title": "Head of Engineering",
            "provider": "apollo", "email_status": "verified",
        }])
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])):
            _, rows, stats = snapshot([listing(), listing(2, department="Sales")], company=company, apollo=apollo)
        self.assertEqual(stats["companies_processed"], 1)
        self.assertEqual([r["outreach"]["review_email"] for r in rows],
                         ["anya@northgrid.io", "ian@northgrid.io"])

    def test_confirmed_managers_skip_paid_search_for_their_postings_only(self):
        from unittest.mock import MagicMock, patch
        company = cached(60, enriched_at="2026-01-01T00:00:00Z")
        apollo = MagicMock(disabled=False)
        apollo.enrich.return_value = (None, None, [])
        raw = {("jobs", 1): "Hiring Manager: Anya Sen, anya@northgrid.io"}
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])):
            _, rows, _ = snapshot([listing()], raw, company=company, apollo=apollo)
            self.assertEqual(rows[0]["outreach"]["primary_email"], "anya@northgrid.io")
            apollo.enrich.assert_not_called()
            snapshot([listing(), listing(2, department="Sales")], raw, company=company, apollo=apollo)
            self.assertEqual(apollo.enrich.call_args.kwargs["departments"], ["Sales"])

    def test_paid_cooldown_prevents_weekly_reburn_and_budget_exhaustion_leaves_domain_eligible(self):
        from unittest.mock import MagicMock, patch
        company = cached(
            200,
            enriched_at="2026-12-19T00:00:00Z",
            last_error="crawl:Timeout",
            discovery={
                "version": 3,
                "departments": ["Engineering"],
                "manager_names": [],
                "paid_attempted_at": "2026-12-19T00:00:00Z",
                "paid_departments": ["Engineering"],
                "paid_manager_names": [],
                "checks": {"maya@northgrid.io": "verified"},
            },
        )
        apollo = MagicMock(name="apollo", disabled=False)
        apollo.name = "apollo"
        apollo.tracker = ce.CreditTracker(limits={"apollo": 1})
        hunter = MagicMock(name="hunter", disabled=False)
        hunter.name = "hunter"
        hunter.tracker = apollo.tracker
        raw = {("jobs", 1): "Hiring Manager: Maya Sen, maya@northgrid.io"}

        with patch.object(ce, "check_mx_details", return_value=(True, None, [])):
            # Within 90-day window (even with last_error & uncovered dept), do not re-run paid discovery.
            _, _, stats = snapshot([listing(department="Engineering")], company=company, apollo=apollo, hunter=hunter)
            self.assertEqual(stats["companies_processed"], 0)
            apollo.enrich.assert_not_called()
            hunter.enrich.assert_not_called()

            # Cached Hunter verification verdict is reused without calling verify_email again.
            ce.enrich_company(
                DOMAIN,
                {**listing(), "jobs_30d": 1, "departments": {"Engineering"}, "existing": company,
                 "search_departments": ["Engineering"], "manager_names": [], "reporting_titles": [],
                 "job_managers": [{"email": "maya@northgrid.io", "title": "Hiring Manager"}],
                 "all_jobs_have_manager": True},
                apollo, hunter, None,
                precomputed_mx=(True, None),
                precomputed_site={"employee_count": 200, "headcount_source": "apollo"},
                precomputed_wikidata={},
                refresh_days=90,
                now=NOW,
            )
            hunter.verify_email.assert_not_called()

            # A domain previously run in --skip-paid (no paid_attempted_at) becomes eligible when paid is on.
            free_only = cached(
                200,
                enriched_at="2026-12-28T00:00:00Z",
                discovery={"version": 3, "departments": ["Engineering"], "manager_names": [], "checks": {}},
            )
            apollo.tracker.record_status("apollo", "budget_exhausted")
            apollo.enrich.return_value = (None, None, [])
            saved, _, stats2 = snapshot([listing(department="Engineering")], company=free_only, apollo=apollo)
            self.assertEqual(stats2["companies_processed"], 1)
            self.assertIsNone(saved[0]["discovery"]["paid_attempted_at"])

            # When budget actually allows a search, paid_attempted_at and paid_departments are recorded.
            apollo.tracker.record_status("apollo", "ok")
            saved2, _, _ = snapshot([listing(department="Engineering")], company=free_only, apollo=apollo)
            self.assertEqual(saved2[0]["discovery"]["paid_attempted_at"], NOW.isoformat())
            self.assertEqual(saved2[0]["discovery"]["paid_departments"], ["Engineering"])

            # A newly added department still runs paid discovery for ONLY that new department.
            apollo.enrich.reset_mock()
            snapshot(
                [listing(1, department="Engineering"), listing(2, department="Sales")],
                company=company, apollo=apollo,
            )
            self.assertEqual(apollo.enrich.call_args.kwargs["departments"], ["Sales"])

    def test_domain_priority_spends_credits_on_named_and_small_companies_before_enterprises(self):
        from unittest.mock import MagicMock, patch
        jobs = [
            listing(i, company_name="MegaCorp", company_website="https://mega.io")
            for i in range(1, 20)
        ] + [
            listing(30, company_name="NoSize", company_website="https://nosize.io"),
            listing(40, company_name="MidCo", company_website="https://mid.io"),
            listing(50, company_name="TinyCo", company_website="https://tiny.io"),
            listing(60, company_name="NamedCo", company_website="https://named.io"),
        ]
        descs = {("jobs", 60): "Hiring Manager: Sita Kapoor"}
        existing = [
            {"domain": "mega.io", "company_name": "MegaCorp", "employee_count": 10000, "enriched_at": "2026-01-01T00:00:00Z"},
            {"domain": "nosize.io", "company_name": "NoSize", "employee_count": None, "enriched_at": "2026-01-01T00:00:00Z"},
            {"domain": "mid.io", "company_name": "MidCo", "employee_count": 80, "enriched_at": "2026-01-01T00:00:00Z"},
            {"domain": "tiny.io", "company_name": "TinyCo", "employee_count": 12, "enriched_at": "2026-01-01T00:00:00Z"},
            {"domain": "named.io", "company_name": "NamedCo", "employee_count": 5000, "enriched_at": "2026-01-01T00:00:00Z"},
        ]
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])):
            results, _, _ = ce.enrich_from_snapshot(
                jobs, raw_descs=descs, existing=existing, now=NOW,
                skip_site_crawl=True, skip_wikidata=True, refresh_days=90,
            )
        self.assertEqual(
            [r["domain"] for r in results],
            ["named.io", "tiny.io", "mid.io", "nosize.io", "mega.io"],
        )


class ExportTests(unittest.TestCase):
    def test_all_jobs_export_even_on_cache_hits_but_one_contact_per_email(self):
        import csv
        import tempfile
        from pathlib import Path
        company = cached(11, primary_name="Tia Lin", primary_title="Founder",
                         primary_email="tia@northgrid.io", primary_email_verified="verified",
                         source_provider="apollo", manual_override=True)
        jobs = [listing(title='=HYPERLINK("untrusted")'), listing(2),
                listing(3, company_website="https://jobs.lever.co/team")]
        with tempfile.TemporaryDirectory() as folder:
            paths = [Path(folder) / name for name in ("companies.csv", "jobs.csv", "emails.csv")]
            _, _, stats = snapshot(jobs, company=company, refresh_days=0,
                                   csv_out=paths[0], job_csv_out=paths[1], email_csv_out=paths[2])
            exports = []
            for path in paths:
                with path.open(encoding="utf8", newline="") as handle:
                    exports.append(list(csv.DictReader(handle)))
        companies, rows, emails = exports
        self.assertEqual([len(companies), len(rows), len(emails)], [1, 3, 1])
        self.assertEqual(rows[0]["primary_email"], "tia@northgrid.io")
        self.assertEqual(rows[0]["source_provider"], "manual")
        self.assertTrue(rows[0]["job_title"].startswith("'="))
        self.assertEqual(rows[2]["match_status"], "missing_domain")
        self.assertEqual(emails[0]["job_count"], "2")
        self.assertEqual(stats["companies_processed"], 0)
        self.assertEqual(stats["distinct_target_emails"], 1)
        self.assertEqual(stats["jobs_with_target_email"], 2)


class ReportTests(unittest.TestCase):
    def test_per_job_queue_counts_safe_addresses_once_and_blocks_shared_restrictions(self):
        import json
        import re
        import enrichment_report as report

        base = {
            "source_table": "jobs", "job_id": "1", "job_title": "Engineer", "jobs_30d": "82",
            "domain": DOMAIN, "employee_count": "80", "target_role": "hiring_manager",
            "match_status": "matched", "primary_email": "amy@northgrid.io",
            "primary_email_verified": "verified", "primary_email_type": "hiring_manager_jd",
            "match_evidence": "Hiring manager </script><script>bad()</script>",
            "restricted": "False", "job_url": "https://[broken",
        }
        rows = [
            base, {**base, "job_id": "2", "primary_email_verified": "mx_valid"},
            {**base, "job_id": "3", "primary_email": "kim@northgrid.io", "restricted": "true"},
            {**base, "job_id": "4", "primary_email": "kim@northgrid.io"},
            {**base, "job_id": "5", "primary_email": "", "review_email": "sam@northgrid.io",
             "match_status": "department_lead"},
            {**base, "job_id": "6", "primary_email": "hr@northgrid.io"},
        ]
        doc = report.build_report_html(rows)
        self.assertNotIn("<script>bad()", doc)
        def embedded(key):
            return json.loads(re.search(f'id="report-{key}">(.*?)</script>', doc, re.S)[1])
        data = {str(r["job_id"]): r for r in embedded("data")}
        self.assertEqual(embedded("meta")["jobs_covered"], 6)
        self.assertEqual(embedded("meta")["total_domains"], 1)
        self.assertEqual(data["1"]["job_url"], "")
        self.assertEqual({k: r["queue"] for k, r in data.items()}, {
            "1": "verified", "2": "check_mailbox", "3": "restricted", "4": "restricted",
            "5": "review_role", "6": "research",
        })
        self.assertEqual([k for k, r in data.items() if r["is_actionable"]], ["1"])


class ZohoJobSyncTests(unittest.TestCase):
    def test_creates_tab_writes_headers_propagates_restrictions_and_skips_unchanged_rows(self):
        import io
        import json
        from contextlib import redirect_stdout
        from unittest.mock import MagicMock, patch
        import zoho_sync as zs

        rows = [
            {
                "source_table": "jobs", "job_id": 1, "published_at": "2026-12-20",
                "company_name": "NorthGrid", "domain": DOMAIN, "title": "=HYPERLINK('x')",
                "department": "Engineering", "location": "Remote", "job_url": "https://northgrid.io/1",
                "employee_count": 80, "size_bucket": "mid_30_300", "target_role": "hiring_manager",
                "best_email": "amy@northgrid.io", "best_email_source": "jd_direct",
                "best_contact_name": "Amy Lin", "best_contact_title": "Hiring Manager",
                "best_linkedin_url": "", "company_linkedin_url": "", "email_status": "verified",
                "confidence": "high", "hiring_clue": "", "match_status": "matched",
                "match_evidence": "Hiring manager", "review_email": "",
                "outreach_restricted": False, "review_name": "", "review_title": "",
            },
            {
                "source_table": "jobs_sustain", "job_id": 1, "published_at": "2026-12-21",
                "company_name": "NorthGrid", "domain": DOMAIN, "title": "Solar Lead",
                "department": "Operations", "location": "Pune", "job_url": "javascript:alert(1)",
                "employee_count": 80, "size_bucket": "mid_30_300", "target_role": "hiring_manager",
                "best_email": "amy@northgrid.io", "best_email_source": "jd_direct",
                "best_contact_name": "Amy Lin", "best_contact_title": "Hiring Manager",
                "best_linkedin_url": "", "company_linkedin_url": "", "email_status": "verified",
                "confidence": "high", "hiring_clue": "", "match_status": "matched",
                "match_evidence": "No recruitment agencies", "review_email": "",
                "outreach_restricted": True, "review_name": "", "review_title": "",
            },
            {
                "source_table": "jobs", "job_id": 2, "published_at": "2026-12-19",
                "company_name": "NorthGrid", "domain": DOMAIN, "title": "Sales Lead",
                "department": "Sales", "location": "Mumbai", "job_url": "https://northgrid.io/2",
                "employee_count": 80, "size_bucket": "mid_30_300", "target_role": "hiring_manager",
                "best_email": None, "best_email_source": "none",
                "best_contact_name": None, "best_contact_title": None,
                "best_linkedin_url": None, "company_linkedin_url": "", "email_status": "unknown",
                "confidence": "none", "hiring_clue": "", "match_status": "department_lead",
                "match_evidence": "Head of Sales", "review_email": "sam@northgrid.io",
                "outreach_restricted": False, "review_name": "Sam Wu", "review_title": "Head of Sales",
            },
        ]
        db = MagicMock()
        db.table.return_value.select.return_value.order.return_value.order.return_value.range.return_value.execute.return_value.data = rows

        client = MagicMock(token_refreshes=1)
        client.list_worksheets.return_value = ["Contacts"]
        client.create_worksheet.return_value = {"status": "success"}
        client.set_headers.return_value = {"status": "success"}
        client.add_records.return_value = {"status": "success"}
        client.update_records.return_value = {"status": "success"}

        first = zs.sync_jobs_to_zoho(db=db, client=client, batch_size=2, env={"ZOHO_DC": "in"})
        self.assertTrue(first["created_worksheet"])
        self.assertTrue(first["initialized_headers"])
        self.assertEqual(first["rows_to_add"], 3)
        self.assertEqual(first["rows_synced"], 3)
        self.assertEqual(first["restricted_jobs"], 2)
        self.assertEqual(first["queue_counts"], {"Check role": 1, "Restricted": 2})
        self.assertEqual(first["batches_succeeded"], 2)
        client.create_worksheet.assert_called_once_with("Job Outreach")
        client.set_headers.assert_called_once_with([label for label, _ in zs.JOB_SHEET_COLUMNS])

        added = [r for call in client.add_records.call_args_list for r in call.args[0]]
        by_key = {r["Job Key"]: r for r in added}
        self.assertEqual(by_key["jobs/1"]["Job Title"], "'=HYPERLINK('x')")
        self.assertEqual(by_key["jobs/1"]["Restricted"], "Yes")
        self.assertEqual(by_key["jobs_sustain/1"]["Job URL"], "")
        self.assertEqual(by_key["jobs/2"]["Target Email"], "")
        self.assertEqual(by_key["jobs/2"]["Review Email"], "sam@northgrid.io")
        self.assertEqual(by_key["jobs/2"]["Review Name"], "Sam Wu")

        # Second sync with one expired job: unchanged live rows are skipped, expired marked Live=No.
        client.reset_mock()
        client.list_worksheets.return_value = ["Contacts", "Job Outreach"]
        client.fetch_headers.return_value = [label for label, _ in zs.JOB_SHEET_COLUMNS] + ["Human Notes"]
        existing = {
            k.lower(): {**v, "row_index": idx}
            for idx, (k, v) in enumerate(by_key.items(), start=2)
        }
        # Simulate Zoho stripping leading apostrophe on formula-escaped title and stringifying int.
        existing["jobs/1"]["Job Title"] = "=HYPERLINK('x')"
        existing["jobs/1"]["Employees"] = "80"
        existing["jobs/99"] = {"Job Key": "jobs/99", "Live": "Yes", "row_index": 9}
        client.fetch_existing_records.return_value = existing

        second = zs.sync_jobs_to_zoho(db=db, client=client, env={"ZOHO_DC": "in"})
        self.assertFalse(second["created_worksheet"])
        self.assertEqual(second["rows_to_add"], 0)
        self.assertEqual(second["rows_to_update"], 0)
        self.assertEqual(second["rows_unchanged"], 3)
        self.assertEqual(second["rows_marked_closed"], 1)
        client.add_records.assert_not_called()
        client.update_records.assert_called_once()
        closed_payload = client.update_records.call_args.args[0]
        self.assertEqual(closed_payload[0]["Job Key"], "jobs/99")
        self.assertEqual(closed_payload[0]["Live"], "No")
        self.assertEqual(closed_payload[0]["row_index"], 9)

        # Refuse to target the existing Contacts tab.
        with self.assertRaises(ValueError):
            zs.sync_jobs_to_zoho(
                db=db, client=client,
                env={"ZOHO_WORKSHEET_NAME": "Contacts", "ZOHO_JOBS_WORKSHEET_NAME": "Contacts"},
            )

        # Verify CLI strips sample_rows by default (no PII in CI logs).
        buf = io.StringIO()
        with patch.object(zs, "sync_to_zoho", return_value={"dry_run": True, "sample_rows": [{"Email": "secret@x.io"}]}):
            with redirect_stdout(buf):
                self.assertEqual(zs.main(["--dry-run"]), 0)
        self.assertNotIn("secret@x.io", buf.getvalue())
        self.assertNotIn("sample_rows", json.loads(buf.getvalue()))

    def test_verify_jobs_reports_missing_tab_without_creating_it(self):
        from unittest.mock import MagicMock
        import zoho_sync as zs

        client = MagicMock(token_refreshes=1)
        client.list_worksheets.return_value = ["Contacts"]
        res = zs.verify_zoho_setup(client=client, env={"ZOHO_DC": "in"}, target="jobs")
        self.assertTrue(res["ok"])
        self.assertEqual(res["target"], "jobs")
        self.assertFalse(res["worksheet_exists"])
        self.assertEqual(res["worksheet_name"], "Job Outreach")
        client.create_worksheet.assert_not_called()

    def test_zoho_client_wire_format_for_worksheet_list_insert_headers_and_skip_paid(self):
        from unittest.mock import MagicMock, patch
        import os
        import zoho_sync as zs

        def resp(payload, code=200):
            r = MagicMock(status_code=code)
            r.json.return_value = payload
            return r

        sess = MagicMock()
        sess.post.side_effect = [
            resp({"access_token": "tok-1", "expires_in": 3600}),
            resp({"status": "success", "worksheet_name": "Job Outreach"}),
            resp({"status": "success"}),
        ]
        sess.get.side_effect = [
            resp({"status": "success", "worksheet_names": [{"worksheet_id": "0#", "worksheet_name": "Contacts"}]}),
            resp({"status": "success", "records": [{"Job Key": "jobs/1", "Live": "Yes", "row_index": 2}]}),
        ]
        client = zs.ZohoSheetClient(
            "cid", "csec", "rtok", "wb1", worksheet_name="Job Outreach", dc="in",
            session=sess, min_interval_sec=0.0, sleep_fn=lambda _s: None,
        )
        self.assertEqual(client.list_worksheets(), ["Contacts"])
        client.create_worksheet("Job Outreach")
        client.set_headers(["Job Key", "Live", "A, B"])
        recs = client.fetch_existing_records("Job Key")
        self.assertEqual(recs["jobs/1"]["row_index"], 2)
        self.assertIn("method=worksheet.list", sess.get.call_args_list[0].args[0])
        self.assertIn("method=worksheet.insert", sess.post.call_args_list[1].args[0])
        self.assertEqual(sess.post.call_args_list[1].kwargs["data"]["worksheet_name"], "Job Outreach")
        self.assertIn("method=worksheet.csvdata.set", sess.post.call_args_list[2].args[0])
        self.assertEqual(sess.post.call_args_list[2].kwargs["data"]["data"], 'Job Key,Live,"A, B"')

        db = MagicMock()
        db.table.return_value.select.return_value.range.return_value.execute.return_value.data = []
        db.rpc.return_value.execute.return_value.data = 0
        args = ce.parse_args(["--skip-paid", "--skip-site-crawl", "--skip-wikidata"])
        with patch.dict(os.environ, {"APOLLO_API_KEY": "k", "HUNTER_API_KEY": "h", "SNOV_CLIENT_ID": "i", "SNOV_CLIENT_SECRET": "s"}), \
             patch.object(ce, "load_live_jobs", return_value=[]), \
             patch.object(ce, "load_existing_company_contacts", return_value={}), \
             patch.object(ce, "load_raw_descriptions", return_value={}), \
             patch.object(ce, "ApolloProvider", side_effect=AssertionError("Apollo must stay off")), \
             patch.object(ce, "HunterProvider", side_effect=AssertionError("Hunter must stay off")), \
             patch.object(ce, "SnovProvider", side_effect=AssertionError("Snov must stay off")):
            summary = ce.run_pipeline(args, db=db)
        self.assertEqual(summary["providers_enabled"], {"apollo": False, "hunter": False, "snov": False})
