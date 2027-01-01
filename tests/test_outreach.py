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
        self.assertIsNone(ce.extract_headcount_from_text("Company size: 10–20"))
        self.assertEqual(ce.extract_headcount_from_text("Company size: 1001"), 1001)
        self.assertIsNone(ce.extract_headcount_from_text("500+ employees worldwide"))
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
            response({"status": "completed", "data": {"employees": 8}}),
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
            ["named.io", "tiny.io", "mid.io", "mega.io", "nosize.io"],
        )


class LiveEvidenceTests(unittest.TestCase):
    def test_distinct_engineering_disciplines(self):
        from contact_matching import department_match, job_department
        civil = job_department({"title": "Senior Structural Engineer", "department": "Sales"})
        self.assertTrue(department_match("Head of Civil Engineering", [civil]))
        self.assertFalse(department_match("Head of Electrical Engineering", [civil]))
        self.assertFalse(department_match("Head of Software Engineering", [civil]))
        self.assertTrue(department_match("HSE Manager", [job_department({"title": "EHS Officer"})]))

    def test_full_address_published_separately_stays_in_review(self):
        from unittest.mock import patch
        site = {"employee_count": 8, "headcount_source": "jsonld",
                "people": [{"name": "Alba Ruiz", "title": "Co-Founder", "provider": "jsonld"}],
                "emails": ["alba.ruiz@northgrid.io", "unrelated@northgrid.io"]}
        with patch.object(ce, "_fetch_free_signals", return_value=(True, None, site, {}, [])):
            _, rows, summary = ce.enrich_from_snapshot([listing()], now=NOW)
        decision = rows[0]["outreach"]
        self.assertIsNone(decision["primary_email"])
        self.assertEqual(decision["review_email"], "alba.ruiz@northgrid.io")
        self.assertEqual(summary["distinct_review_emails"], 1)

    def test_phone_and_sentence_punctuation_do_not_drop_the_manager(self):
        raw = {
            ("jobs", 1): "Lisätietoja tehtävästä antaa osastopäällikkö Maija Mäki, p. 050 123 4567, maija.maki@northgrid.io. Jos kiinnostuit, hae.",
            ("jobs", 2): "Lars Dahl, rekryterande chef\nTel. 010-505 08 78\nlars.dahl@northgrid.io",
            ("jobs", 3): "People Operations Manager Alice West\n+46 10 505 68 46\nalice.west@northgrid.io",
        }
        _, rows, _ = snapshot([listing(i) for i in range(1, 4)], raw)
        lead, manager, hr = [r["outreach"] for r in rows]
        self.assertEqual(lead["review_email"], "maija.maki@northgrid.io")
        self.assertEqual(lead["primary_name"], "Maija Mäki")
        self.assertIsNone(lead["primary_email"])
        self.assertEqual(manager["primary_email"], "lars.dahl@northgrid.io")
        self.assertEqual(hr["match_status"], "missing_contact")

    def test_reuse_published_address_only_for_explicit_supervisor(self):
        raw = {
            ("jobs", 1): "For questions: Marta West, Section Manager, marta.west@northgrid.io",
            ("jobs", 2): "You will report directly to Marta West.",
        }
        jobs = [listing(i) for i in range(1, 4)]
        _, rows, _ = snapshot(jobs, raw)
        self.assertEqual([r["outreach"]["primary_email"] for r in rows], [None, "marta.west@northgrid.io", None])
        raw["jobs", 3] = "Recruiter: Marta West, marta.west@northgrid.io"
        _, rows, _ = snapshot(jobs, raw)
        self.assertTrue(all(not r["outreach"]["primary_email"] and not r["outreach"]["review_email"] for r in rows))

    def test_bands_route_without_inventing_exact_employee_counts(self):
        from unittest.mock import patch
        import zoho_sync as zs
        import outreach_exports as oe
        for text, role, display in [
            ("Company size: 1–10", "founder", "1–10"),
            ("Company size: 11–50", "unknown", "11–50"),
            ("We employ 500+ employees", "hiring_manager", "500+"),
            ("With 18,000 experts worldwide, we build bridges. We are 19,000 colleagues present in 40 countries.",
             "hiring_manager", "18000–19000"),
        ]:
            with self.subTest(text=text), patch.object(ce, "check_mx_details", return_value=(True, None, [])):
                job = listing(company_description=text)
                raw = {("jobs", 1): "Hiring Manager: Jay Long, jay@northgrid.io\nFounder: Abby Wong, abby@northgrid.io"}
                companies, rows, _ = snapshot([job], raw, company=cached(None))
                company = companies[0]
                self.assertIsNone(company["employee_count"])
                self.assertEqual(company["target_role"], role)
                exported = oe.job_export(job, rows[0], company)
                prepared = zs._prepare_job_rows([exported], NOW.isoformat())[0]
                self.assertEqual(prepared["employee_count"], display)
                self.assertEqual(prepared["queue"], "Needs research" if role == "unknown" else "Check mailbox")

    def test_suspicious_provider_count_requires_corroboration(self):
        from unittest.mock import patch
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])):
            companies, rows, _ = snapshot([listing(), listing(2, title="Product Director")],
                                          company=cached(1))
        self.assertIsNone(companies[0]["employee_count"])
        self.assertEqual(rows[0]["outreach"]["match_status"], "missing_headcount")


class MultiContactTests(unittest.TestCase):
    def test_plural_cofounders_on_cache_hit_export_once_per_job_and_email(self):
        import csv
        import tempfile
        from pathlib import Path
        import zoho_sync as zs

        company = cached(12, primary_title="Founder", primary_name="Lara West",
                         primary_email="lara@northgrid.io", primary_email_verified="verified")
        raw = {("jobs", 1): "Co-founders: Lara West, lara@northgrid.io and Alan Wong, alan@northgrid.io",
               ("jobs", 2): "No recruitment agencies."}
        with tempfile.TemporaryDirectory() as folder:
            jobs, emails = Path(folder) / "jobs.csv", Path(folder) / "emails.csv"
            _, _, stats = snapshot([listing(), listing(2)], raw, company=company,
                                   job_csv_out=jobs, email_csv_out=emails)
            with jobs.open() as f:
                rows = list(csv.DictReader(f))
            with emails.open() as f:
                recipients = list(csv.DictReader(f))
        self.assertEqual(stats["jobs_with_target_email"], 2)
        self.assertEqual(stats["jobs_needing_research"], 0)
        self.assertEqual(len(rows), 4)
        self.assertEqual({r["primary_email"] for r in recipients}, {"lara@northgrid.io", "alan@northgrid.io"})
        self.assertTrue(all(r["job_count"] == "2" and r["queue"] == "restricted" for r in recipients))
        prepared = zs._prepare_job_rows(rows, NOW.isoformat())
        self.assertEqual({r["job_key"] for r in prepared}, {"jobs/1", "jobs/1/2", "jobs/2", "jobs/2/2"})

    def test_title_overrides_broad_department_without_promoting_team_leads(self):
        company = cached(2000, alt_contacts=[
            {"title": title, "email": name + "@northgrid.io", "email_status": "verified"}
            for name, title in [("ana", "Head of Engineering"), ("kai", "Engineering Manager"),
                                ("max", "Sales Director"), ("sam", "Head of People"),
                                ("sue", "Technical Recruiter"), ("tim", "Data Engineering Manager")]
        ])
        jobs = [listing(i, title=title, department="Engineering & Sales") for i, title in enumerate(
            ["Backend Developer", "Account Executive", "Data Scientist"])]
        _, rows, stats = snapshot(jobs, company=company)
        self.assertEqual(stats["jobs_with_target_email"], 0)
        for row, department, expected in zip(rows, ["Engineering", "Sales", "Data"],
                                             [{"ana", "kai"}, {"max"}, {"tim"}]):
            first = row["outreach"]
            self.assertEqual(first["department"], department)
            self.assertEqual({person["review_email"].split("@")[0]
                              for person in [first, *first["additional_contacts"]]}, expected)

    def test_multiple_managers_stay_on_their_own_job_and_hr_is_blocked(self):
        raw = {("jobs", 1): "Hiring Manager: Lara West, lara@northgrid.io\n"
                            "Hiring Manager: Alan Wong, alan@northgrid.io\n"
                            "Hiring Manager: HR Business Partner Eve Grey, eve@northgrid.io\n"
                            "Hiring Manager: Jon Page, jon@northgrid.io\n"
                            "Recruiter: Jon Page, jon@northgrid.io"}
        _, rows, stats = snapshot([listing(), listing(2)], raw)
        first = rows[0]["outreach"]
        self.assertEqual({p["primary_email"] for p in [first, *first["additional_contacts"]]},
                         {"lara@northgrid.io", "alan@northgrid.io"})
        self.assertFalse(rows[1]["outreach"]["primary_email"])
        self.assertEqual(stats["jobs_with_target_email"], 1)

    def test_recheck_legacy_estimate_and_preserve_conflict(self):
        from unittest.mock import patch
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])):
            companies, rows, _ = snapshot(
                [listing(company_description="We employ 18 employees."), listing(2)],
                {("jobs", 2): "We have 400 employees. Hiring Manager: Alan Wong, alan@northgrid.io"},
                company=cached(15, headcount_source="site_text"))
        self.assertEqual(companies[0]["discovery"]["headcount_claims"],
                         {"company_description": [18], "job_description": [400]})
        self.assertIsNone(companies[0]["employee_count"])
        self.assertTrue(all(r["outreach"]["match_status"] == "missing_headcount" for r in rows))

    def test_no_guesses_or_paid_calls_by_default(self):
        for text in ["Our platform serves 800 employees", "Join a team of 10 engineers",
                     "Company size: 1–10", "We have 35+ employees", "Team size: 8",
                     "We have 18 employees in our sales team", "We employ 25 people. We employ 60 people."]:
            self.assertIsNone(ce.extract_headcount_from_text(text), text)
        self.assertEqual(ce.extract_headcount_from_text("We have 1,250 employees worldwide."), 1250)
        self.assertTrue(ce.parse_args([]).skip_paid)
        self.assertFalse(ce.parse_args(["--use-paid"]).skip_paid)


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
        db.table.return_value.select.return_value.order.return_value.order.return_value.order.return_value.range.return_value.execute.return_value.data = rows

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
        with patch.dict(zs.os.environ, {}, clear=True), patch.object(
            zs, "sync_to_zoho", return_value={"dry_run": True, "sample_rows": [{"Email": "secret@x.io"}]}
        ):
            with redirect_stdout(buf):
                self.assertEqual(zs.main(["--mode", "companies", "--dry-run"]), 0)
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


class ContractAndHardeningTests(unittest.TestCase):
    def test_zoho_view_select_fields_match_sql_view_columns(self):
        import re
        from pathlib import Path
        import zoho_sync as zs

        sql = Path("sql/contact_enrichment.sql").read_text(encoding="utf-8")
        match = re.search(
            r"create\s+or\s+replace\s+view\s+public\.v_job_outreach_contacts\b.*?\bfrom\s+checked\s*;",
            sql,
            re.S | re.I,
        )
        self.assertIsNotNone(match)
        view_sql = match.group(0)
        selects = list(re.finditer(r"\bselect\s+", view_sql, re.I))
        self.assertTrue(selects)
        tail = view_sql[selects[-1].end():]
        select_match = re.match(r"(.*)\bfrom\s+checked\s*;", tail, re.S | re.I)
        self.assertIsNotNone(select_match)
        raw_select = select_match.group(1)

        # Split top-level comma expressions respecting parentheses.
        items, buf, depth = [], [], 0
        for ch in raw_select:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if ch == "," and depth == 0:
                items.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        if "".join(buf).strip():
            items.append("".join(buf).strip())

        sql_cols = set()
        for expr in items:
            alias = re.search(r"\bas\s+([a-z_][a-z0-9_]*)\s*$", expr, re.I)
            sql_cols.add(alias.group(1) if alias else expr.strip().split(".")[-1])

        py_cols = {c.strip() for c in zs._VIEW_SELECT_FIELDS.split(",") if c.strip()}
        self.assertEqual(py_cols, sql_cols)

    def test_enrichment_report_normalize_row_covers_job_fields(self):
        import enrichment_report as er
        import outreach_exports as oe

        row = {
            "source_table": "jobs", "job_id": 1, "job_title": "Engineer",
            "department": "Engineering", "location": "Remote",
            "job_url": "https://northgrid.io/1", "published_at": "2026-12-20",
            "expiry_date": "2027-01-20", "match_status": "matched",
            "match_evidence": "JD", "review_email": "", "restricted": False,
            "recipient_restricted": False, "domain": DOMAIN,
            "company_name": "NorthGrid", "company_website": f"https://{DOMAIN}",
            "jobs_30d": 1, "employee_count": 50, "headcount_source": "apollo",
            "size_bucket": "mid_30_300", "target_role": "hiring_manager",
            "primary_name": "Maya Sen", "primary_title": "Hiring Manager",
            "primary_email": "maya@northgrid.io", "primary_email_type": "hiring_manager_jd",
            "primary_email_verified": "verified",
            "primary_linkedin_url": "https://www.linkedin.com/in/maya",
            "company_linkedin_url": "https://www.linkedin.com/company/northgrid",
            "mx_valid": True, "source_provider": "jd_direct", "confidence": "high",
            "notes": "", "last_error": "", "updated_at": NOW.isoformat(),
        }
        norm = er._normalize_row(row)
        expected = set(oe.JOB_FIELDS) - {"queue"}  # queue assigned by annotate_queue in build_report_html
        self.assertTrue(expected.issubset(norm.keys()), f"Missing keys: {expected - set(norm.keys())}")

    def test_export_url_formula_and_subdomain_mx_queue_parity(self):
        import csv
        import tempfile
        from pathlib import Path
        import enrichment_report as er
        import outreach_exports as oe
        import zoho_sync as zs

        self.assertEqual(oe.safe_http_url("https://:pass@example.com/"), "")
        self.assertEqual(oe.safe_http_url("https://user@example.com/"), "")
        self.assertEqual(oe.safe_http_url("https://example.com/\x00"), "")
        self.assertEqual(er._safe_http_url("https://:pass@example.com/"), "")
        self.assertEqual(er._normalize_size("", 0), "unknown")
        self.assertEqual(er._normalize_size("", -5), "unknown")
        self.assertEqual(er._normalize_size("", 5_000_001), "unknown")
        self.assertEqual(er._normalize_size("", 5_000_000), "enterprise_gt300")

        self.assertEqual(oe.spreadsheet_value("\t1+1"), "'\t1+1")
        self.assertEqual(oe.spreadsheet_value("\r1+1"), "'\r1+1")
        self.assertEqual(oe.spreadsheet_value("  =1+1"), "'  =1+1")

        with tempfile.TemporaryDirectory() as td:
            out_csv = Path(td) / "jobs.csv"
            oe.write_csv([{
                "job_url": "javascript:alert(1)",
                "company_website": "https://:secret@acme.io",
                "primary_linkedin_url": "https://www.linkedin.com/in/alice",
                "company_linkedin_url": "data:text/html,x",
                "notes": "\t1+1",
            }], out_csv, fields=oe.JOB_FIELDS)
            with out_csv.open(encoding="utf-8", newline="") as f:
                written = next(csv.DictReader(f))
            self.assertEqual(written["job_url"], "")
            self.assertEqual(written["company_website"], "")
            self.assertEqual(written["primary_linkedin_url"], "https://www.linkedin.com/in/alice")
            self.assertEqual(written["company_linkedin_url"], "")
            self.assertEqual(written["notes"], "'\t1+1")

        # Subdomain MX failure applies only when the email host equals row domain.
        sub_rows = [
            {
                "domain": "corporate.target.com", "mx_valid": False,
                "employee_count": 200, "target_role": "hiring_manager",
                "match_status": "matched", "primary_email": "alice@target.com",
                "primary_email_verified": "verified",
            },
            {
                "domain": "corporate.target.com", "mx_valid": False,
                "employee_count": 200, "target_role": "hiring_manager",
                "match_status": "matched", "primary_email": "bob@corporate.target.com",
                "primary_email_verified": "verified",
            },
        ]
        oe.annotate_queue(sub_rows)
        self.assertEqual([r["queue"] for r in sub_rows], ["verified", "research"])

        # Zoho _prepare_job_rows uses annotate_queue (demotes invalid/freemail/role mismatch).
        prepared = zs._prepare_job_rows([
            {
                "source_table": "jobs", "job_id": 1, "domain": DOMAIN,
                "employee_count": 80, "target_role": "hiring_manager",
                "match_status": "job_lead", "review_email": "bad@gmail.com",
                "email_status": "unknown", "outreach_restricted": False,
            },
            {
                "source_table": "jobs", "job_id": 2, "domain": DOMAIN,
                "employee_count": 80, "target_role": "hiring_manager",
                "match_status": "verify_email", "review_email": "x@northgrid.io",
                "email_status": "invalid", "outreach_restricted": False,
            },
            {
                "source_table": "jobs", "job_id": 3, "domain": DOMAIN,
                "employee_count": "1,000", "target_role": "hiring_manager",
                "match_status": "matched", "best_email": "maya@northgrid.io",
                "email_status": "verified", "outreach_restricted": "true",
            },
            {
                "source_table": "jobs", "job_id": 4, "domain": DOMAIN,
                "employee_count": 80, "target_role": "hiring_manager",
                "match_status": "matched", "best_email": "maya@northgrid.io",
                "email_status": "verified", "outreach_restricted": False,
            },
        ], NOW.isoformat())
        by_key = {r["job_key"]: r["queue"] for r in prepared}
        self.assertEqual(by_key, {
            "jobs/1": "Needs research",
            "jobs/2": "Needs research",
            "jobs/3": "Restricted",
            "jobs/4": "Restricted",
        })

        # Formula neutralization covers domain, job_key, non-numeric ints, and URLs in companies mode.
        self.assertEqual(zs._sanitize_cell("=1+1", is_int=True), "'=1+1")
        self.assertEqual(zs._sanitize_cell("1,000", is_int=True), 1000)
        mapped_job = zs.map_job_to_sheet_row({
            "job_key": "=1+1", "domain": "+evil.io", "employee_count": "=2+2",
            "job_url": "https://:pass@northgrid.io/1",
        })
        self.assertEqual(mapped_job["Job Key"], "'=1+1")
        self.assertEqual(mapped_job["Domain"], "'+evil.io")
        self.assertEqual(mapped_job["Employees"], "'=2+2")
        self.assertEqual(mapped_job["Job URL"], "")
        mapped_co = zs.map_contact_to_sheet_row({
            "domain": "@evil.io",
            "primary_linkedin_url": "javascript:alert(1)",
            "company_linkedin_url": "https://www.linkedin.com/company/northgrid",
        })
        self.assertEqual(mapped_co["Domain"], "'@evil.io")
        self.assertEqual(mapped_co["LinkedIn"], "")
        self.assertEqual(mapped_co["Company LinkedIn"], "https://www.linkedin.com/company/northgrid")

        # Verify directory.js csvCell guards bare tab/CR and uses Object.hasOwn.
        js_src = Path("outreach_report/directory.js").read_text(encoding="utf-8")
        self.assertIn(r"/^[\t\r]|^\s*[=+\-@]/", js_src)
        self.assertIn("Object.hasOwn(", js_src)

    def test_zoho_records_add_no_retry_http200_waf_error_flags_and_redirects(self):
        import requests
        from unittest.mock import MagicMock
        import zoho_sync as zs

        def resp(code=200, payload=None, json_exc=None):
            r = MagicMock(status_code=code, headers={})
            if json_exc:
                r.json.side_effect = json_exc
            else:
                r.json.return_value = payload
            return r

        # 1. worksheet.records.add must NOT retry on ReadTimeout, 502, or 2873.
        for fail in (
            requests.ReadTimeout("timed out"),
            resp(502, {"status": "failure"}),
            resp(200, {"status": "failure", "error_code": 2873}),
        ):
            with self.subTest(fail=repr(fail)):
                sess = MagicMock()
                sess.post.side_effect = [
                    resp(200, {"access_token": "tok", "expires_in": 3600}),
                    fail,
                ]
                client = zs.ZohoSheetClient(
                    "cid", "csec", "rtok", "wb-secret-99", dc="in",
                    session=sess, min_interval_sec=0.0, sleep_fn=lambda _s: None,
                )
                with self.assertRaises(zs.ZohoAPIError):
                    client.add_records([{"Job Key": "jobs/1"}])
                self.assertEqual(sess.post.call_count, 2)  # 1 OAuth + 1 add (no retry)
                self.assertFalse(sess.post.call_args_list[0].kwargs["allow_redirects"])
                self.assertFalse(sess.post.call_args_list[1].kwargs["allow_redirects"])

        # 2. HTTP 401 on worksheet.records.add still refreshes once (pre-execution reject).
        sess_401 = MagicMock()
        sess_401.post.side_effect = [
            resp(200, {"access_token": "tok1", "expires_in": 3600}),
            resp(401, {"error_code": 2401, "error_message": "bad token"}),
            resp(200, {"access_token": "tok2", "expires_in": 3600}),
            resp(200, {"status": "success"}),
        ]
        c_401 = zs.ZohoSheetClient(
            "cid", "csec", "rtok", "wb-secret", dc="in",
            session=sess_401, min_interval_sec=0.0, sleep_fn=lambda _s: None,
        )
        self.assertEqual(c_401.add_records([{"Job Key": "jobs/1"}])["status"], "success")
        self.assertEqual(c_401.token_refreshes, 2)

        # 3. HTTP 200 HTML WAF page / non-success status raises loudly.
        sess_waf = MagicMock()
        sess_waf.post.return_value = resp(200, {"access_token": "tok", "expires_in": 3600})
        sess_waf.get.side_effect = [
            resp(200, json_exc=ValueError("<html>WAF</html>")),
            resp(200, {}),
        ]
        c_waf = zs.ZohoSheetClient(
            "cid", "csec", "rtok", "wb-secret", dc="in",
            session=sess_waf, min_interval_sec=0.0, sleep_fn=lambda _s: None,
        )
        with self.assertRaises(zs.ZohoAPIError):
            c_waf.list_worksheets()
        with self.assertRaises(zs.ZohoAPIError):
            c_waf.fetch_existing_records("Job Key")

        # 4. Raw error_message & workbook_id scrubbed, blank/not-found recovery preserved.
        sess_flags = MagicMock()
        sess_flags.post.return_value = resp(200, {"access_token": "tok", "expires_in": 3600})
        sess_flags.get.side_effect = [
            resp(200, {"status": "failure", "error_code": 2999, "error_message": "Worksheet is empty alice@x.io wb-secret"}),
            resp(200, {"status": "failure", "error_code": 2999, "error_message": "No records alice@x.io wb-secret"}),
            resp(200, {"status": "failure", "error_code": 2999, "error_message": "Worksheet not found alice@x.io wb-secret"}),
            resp(302, {"status": "success"}),
        ]
        c_flags = zs.ZohoSheetClient(
            "cid", "csec", "rtok", "wb-secret", dc="in",
            session=sess_flags, min_interval_sec=0.0, sleep_fn=lambda _s: None,
        )
        self.assertEqual(c_flags.fetch_headers(), [])
        self.assertEqual(c_flags.fetch_existing_records("Job Key"), {})
        with self.assertRaises(zs.ZohoAPIError) as ctx_nf:
            c_flags.fetch_headers()
        self.assertNotIn("alice@x.io", str(ctx_nf.exception))
        self.assertNotIn("wb-secret", str(ctx_nf.exception))
        self.assertIn("worksheet_not_found", ctx_nf.exception.error_flags)
        with self.assertRaises(zs.ZohoAPIError) as ctx_302:
            c_flags.list_worksheets()
        self.assertEqual(ctx_302.exception.status_code, 302)
        self.assertNotIn("wb-secret", c_flags._scrub("oops wb-secret"))

        # 5. create_worksheet tolerates already-exists after retry commit.
        sess_cw = MagicMock()
        sess_cw.post.side_effect = [
            resp(200, {"access_token": "tok", "expires_in": 3600}),
            requests.ReadTimeout("timeout after commit"),
            resp(200, {"status": "failure", "error_code": 2881, "error_message": "Worksheet already exists"}),
        ]
        sess_cw.get.return_value = resp(
            200, {"status": "success", "worksheet_names": [{"worksheet_name": "job outreach"}]}
        )
        c_cw = zs.ZohoSheetClient(
            "cid", "csec", "rtok", "wb-secret", dc="in",
            session=sess_cw, min_interval_sec=0.0, sleep_fn=lambda _s: None,
        )
        cw_res = c_cw.create_worksheet("Job Outreach")
        self.assertTrue(cw_res["already_exists"])
        self.assertEqual(cw_res["worksheet_name"], "job outreach")

    def test_zoho_timestamps_empty_view_tab_collision_compare_and_mark_synced(self):
        import io
        import json
        import os
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        from unittest.mock import MagicMock, patch
        import scraper_utils as su
        import zoho_sync as zs

        # 1. Python 3.10-safe Postgres timestamps.
        dt = zs._parse_ts("2026-12-28 14:58:54.49157+00")
        self.assertIsNotNone(dt)
        self.assertEqual((dt.year, dt.month, dt.day, dt.microsecond), (2026, 12, 28, 491570))
        self.assertIsNotNone(zs._parse_ts("2026-12-28T14:58:54.123456789-05"))
        self.assertIsNotNone(zs._parse_ts("2026-12-28T14:58+0530"))
        self.assertFalse(zs.needs_zoho_sync({
            "synced_to_zoho_at": "2026-12-28 14:58:54.49157+00",
            "updated_at": "2026-12-28 14:58:54.49157+00",
        }))
        self.assertTrue(zs.needs_zoho_sync({
            "synced_to_zoho_at": "2026-12-28 14:58:54.49157+00",
            "updated_at": "2026-12-28 15:00:00.1+00",
        }))

        # 2. verify_headers never leaks actual Row 1 cell contents.
        hdr_client = MagicMock()
        hdr_client.fetch_headers.return_value = ["alice@secret.io"] * len(zs.JOB_SHEET_COLUMNS)
        with self.assertRaises(zs.ZohoAPIError) as ctx_hdr:
            zs.verify_headers(hdr_client, columns=zs.JOB_SHEET_COLUMNS)
        self.assertIn("col 1", str(ctx_hdr.exception))
        self.assertNotIn("alice@secret.io", str(ctx_hdr.exception))

        # 3. Case-insensitive tab-collision guards in verify, sync_jobs, and sync_to_zoho.
        collision_env = {"ZOHO_WORKSHEET_NAME": "Contacts", "ZOHO_JOBS_WORKSHEET_NAME": "contacts"}
        with self.assertRaises(ValueError):
            zs.verify_zoho_setup(client=MagicMock(), env=collision_env, target="jobs")
        with self.assertRaises(ValueError):
            zs.sync_jobs_to_zoho(db=MagicMock(), client=MagicMock(), env=collision_env)
        with self.assertRaises(ValueError):
            zs.sync_to_zoho(db=MagicMock(), client=MagicMock(), env=collision_env)

        # 4. Empty view refuses mass-close and neutralizes Job Key on normal close.
        db_empty = MagicMock()
        db_empty.table.return_value.select.return_value.order.return_value.order.return_value.order.return_value.range.return_value.execute.return_value.data = []
        client_empty = MagicMock(token_refreshes=1)
        client_empty.list_worksheets.return_value = ["Contacts", "job outreach"]
        client_empty.fetch_headers.return_value = [label for label, _ in zs.JOB_SHEET_COLUMNS]
        client_empty.fetch_existing_records.return_value = {
            "jobs/1": {"Job Key": "jobs/1", "Live": "Yes", "row_index": 2}
        }
        empty_summary = zs.sync_jobs_to_zoho(db=db_empty, client=client_empty, env={"ZOHO_DC": "in"})
        self.assertTrue(empty_summary["mass_close_blocked"])
        self.assertEqual(empty_summary["rows_marked_closed"], 0)
        self.assertIn("mass_close_blocked:empty_live_view", empty_summary["errors"])
        client_empty.update_records.assert_not_called()

        # Non-empty view closes formula-like Job Key safely.
        db_one = MagicMock()
        db_one.table.return_value.select.return_value.order.return_value.order.return_value.order.return_value.range.return_value.execute.return_value.data = [
            {"source_table": "jobs", "job_id": 2, "domain": DOMAIN, "employee_count": 50,
             "target_role": "hiring_manager", "match_status": "missing_contact"}
        ]
        client_one = MagicMock(token_refreshes=1)
        client_one.list_worksheets.return_value = ["Contacts", "Job Outreach"]
        client_one.fetch_headers.return_value = [label for label, _ in zs.JOB_SHEET_COLUMNS]
        client_one.fetch_existing_records.return_value = {
            "=evil/1": {"Job Key": "=evil/1", "Live": "Yes", "row_index": 3}
        }
        closed_sum = zs.sync_jobs_to_zoho(db=db_one, client=client_one, env={"ZOHO_DC": "in"})
        self.assertFalse(closed_sum["mass_close_blocked"])
        self.assertEqual(client_one.update_records.call_args.args[0][0]["Job Key"], "'=evil/1")

        # 5. _norm_compare / _job_row_changed avoid phantom re-updates.
        self.assertEqual(zs._norm_compare("1,000", is_int=True), "1000")
        self.assertEqual(zs._norm_compare("a\r\nb"), zs._norm_compare("a\nb"))
        mapped = {label: "" for label, _ in zs.JOB_SHEET_COLUMNS}
        mapped.update({"Employees": 1000, "Job Title": "Lead\nSolar", "Published At": "2026-12-20"})
        existing_same = {**mapped, "Employees": "1,000", "Job Title": "Lead\r\nSolar", "Published At": "20-Dec-2026"}
        self.assertFalse(zs._job_row_changed(mapped, existing_same))
        self.assertFalse(zs._job_row_changed(mapped, {**existing_same, "Published At": "12/20/2026"}))
        self.assertTrue(zs._job_row_changed(mapped, {**existing_same, "Published At": "2026-12-21"}))

        # 6. _mark_synced adds .lte concurrency guard and counts resp.data length.
        mark_db = MagicMock()
        query = mark_db.table.return_value.update.return_value.in_.return_value
        query.lte.return_value.execute.return_value.data = [{"domain": "a.io"}]
        count = zs._mark_synced(mark_db, ["a.io", "b.io"], "2026-12-29T12:00:00+00:00", "2026-12-29T11:59:00+00:00")
        self.assertEqual(count, 1)
        query.lte.assert_called_once_with("updated_at", "2026-12-29T11:59:00+00:00")

        # 7. CLI defaults --mode to jobs and writes --summary-out cleanly.
        self.assertEqual(zs.parse_args([]).mode, "jobs")
        with tempfile.TemporaryDirectory() as td:
            summary_file = Path(td) / "out" / "zoho_summary.json"
            buf = io.StringIO()
            with patch.dict(os.environ, {}, clear=True), redirect_stdout(buf):
                rc = zs.main(["--summary-out", str(summary_file)])
            self.assertEqual(rc, 0)
            written = json.loads(summary_file.read_text(encoding="utf-8"))
            self.assertEqual(written["target"], "jobs")
            self.assertTrue(written["skipped"])

            # Failure path also writes --summary-out.
            err_file = Path(td) / "err.json"
            with patch.object(zs, "sync_jobs_to_zoho", side_effect=zs.ZohoAPIError("boom")), redirect_stdout(io.StringIO()):
                rc_err = zs.main(["--summary-out", str(err_file)])
            self.assertEqual(rc_err, 1)
            self.assertIn("ZohoAPIError", json.loads(err_file.read_text(encoding="utf-8"))["error"])

        # 8. create_supabase_from_env prefers SUPABASE_SERVICE_ROLE_KEY over SUPABASE_KEY.
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": "svc-key",
            "SUPABASE_KEY": "anon-key",
        }, clear=True), patch("supabase.create_client") as mock_create:
            su.create_supabase_from_env()
            mock_create.assert_called_once_with("https://example.supabase.co", "svc-key")
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": "   ",
            "SUPABASE_KEY": "fallback-key",
        }, clear=True), patch("supabase.create_client") as mock_create:
            su.create_supabase_from_env()
            mock_create.assert_called_once_with("https://example.supabase.co", "fallback-key")


class MatchingFixesTests(unittest.TestCase):
    def test_company_candidates_skips_jd_named_manager(self):
        from contact_matching import company_candidates, select_job_contact

        company = cached(
            80,
            primary_name="Maya Sen", primary_title="Reporting Manager",
            primary_email="maya@northgrid.io", primary_email_verified="verified",
            source_provider="jd_named_manager",
            alt_contacts=[
                {"name": "Alex Wu", "title": "Reporting Manager",
                 "email": "alex@northgrid.io", "email_status": "verified",
                 "provider": "jd_named_manager"},
                {"name": "Sam Lee", "title": "Head of Engineering",
                 "email": "sam@northgrid.io", "email_status": "verified",
                 "provider": "apollo"},
            ],
        )
        self.assertEqual([p["email"] for p in company_candidates(company)], ["sam@northgrid.io"])

        # Cached jd_named_manager must not leak into an unrelated listing that happens to name Maya/Alex;
        # the remaining apollo contact still resolves as a department_lead.
        leaked = select_job_contact(
            listing(), {"domain": DOMAIN, "manager_names": ["Maya Sen", "Alex Wu"]}, company,
        )
        self.assertEqual(leaked["match_status"], "department_lead")
        self.assertIsNone(leaked["primary_email"])
        self.assertEqual(leaked["review_email"], "sam@northgrid.io")

        # Live listing candidate with provider=jd_named_manager still resolves normally.
        live = select_job_contact(
            listing(),
            {"domain": DOMAIN, "manager_names": ["Maya Sen"], "candidates": [{
                "name": "Maya Sen", "title": "Reporting Manager",
                "email": "maya@northgrid.io", "email_status": "verified",
                "provider": "jd_named_manager",
            }]},
            cached(80),
        )
        self.assertEqual(live["match_status"], "matched")
        self.assertEqual(live["primary_email"], "maya@northgrid.io")
        self.assertEqual(live["primary_email_type"], "hiring_manager_jd")

    def test_select_job_contact_uses_discovery_mx_hosts_for_subdomains(self):
        from contact_matching import select_job_contact

        jd = {"domain": DOMAIN, "candidates": [{
            "name": "Maya Sen", "title": "Hiring Manager",
            "email": f"maya@careers.{DOMAIN}", "provider": "jd_direct",
        }]}
        company = cached(80, mx_valid=False, discovery={
            "mx_hosts": {f"careers.{DOMAIN}": True, f"dead.{DOMAIN}": False},
        })
        picked = select_job_contact(listing(), jd, company)
        self.assertEqual(picked["match_status"], "matched")
        self.assertEqual(picked["primary_email"], f"maya@careers.{DOMAIN}")
        self.assertEqual(picked["primary_email_verified"], "mx_valid")
        self.assertEqual(picked["confidence"], "medium")

        dead = select_job_contact(listing(), {"domain": DOMAIN, "candidates": [{
            "name": "Bob Roy", "title": "Hiring Manager",
            "email": f"bob@dead.{DOMAIN}", "provider": "jd_direct",
        }]}, company)
        self.assertEqual(dead["match_status"], "missing_contact")
        self.assertIsNone(dead["primary_email"])

        # Legacy row without discovery.mx_hosts and non-bool values preserve existing behavior.
        for bad_mx in ({}, {"mx_hosts": {f"careers.{DOMAIN}": 1}}, {"mx_hosts": {f"careers.{DOMAIN}": "true"}}):
            with self.subTest(discovery=bad_mx):
                res = select_job_contact(listing(), jd, cached(80, mx_valid=True, discovery=bad_mx))
                self.assertEqual(res["match_status"], "verify_email")
                self.assertEqual(res["primary_email_verified"], "unverified")

        # Parent-domain email keeps company["mx_valid"] even if discovery.mx_hosts has the parent key.
        parent = select_job_contact(listing(), {"domain": DOMAIN, "candidates": [{
            "name": "Eve Ng", "title": "Hiring Manager",
            "email": f"eve@{DOMAIN}", "provider": "jd_direct",
        }]}, cached(80, mx_valid=False, discovery={"mx_hosts": {DOMAIN: True}}))
        self.assertEqual(parent["match_status"], "missing_contact")

    def test_select_job_contact_primary_email_type_reflects_source_provider(self):
        from contact_matching import select_job_contact

        for provider in ("jd_direct", "jd_named_manager", "llm_jd"):
            with self.subTest(jd_provider=provider):
                res = select_job_contact(
                    listing(),
                    {"domain": DOMAIN, "manager_names": ["Maya Sen"], "candidates": [{
                        "name": "Maya Sen", "title": "Hiring Manager",
                        "email": f"maya@{DOMAIN}", "email_status": "verified",
                        "provider": provider,
                    }]},
                    cached(80, discovery={"checks": {f"maya@{DOMAIN}": "verified"}}),
                )
                self.assertEqual(res["match_status"], "matched")
                self.assertEqual(res["primary_email_type"], "hiring_manager_jd")

        for provider in ("apollo", "hunter", "snov", "site_crawl", "jsonld", "spa_json", "manual"):
            with self.subTest(non_jd_provider=provider):
                company = cached(
                    80,
                    primary_name="Maya Sen", primary_title="Head of Engineering",
                    primary_email=f"maya@{DOMAIN}", primary_email_verified="verified",
                    source_provider=provider,
                    manual_override=(provider == "manual"),
                )
                res = select_job_contact(
                    listing(), {"domain": DOMAIN, "manager_names": ["Maya Sen"]}, company,
                )
                self.assertEqual(res["match_status"], "matched")
                self.assertEqual(res["source_provider"], provider)
                self.assertEqual(res["primary_email_type"], "direct_named")

        founder = select_job_contact(
            listing(),
            {"domain": DOMAIN, "candidates": [{
                "name": "Una Rao", "title": "Co-Founder",
                "email": f"una@{DOMAIN}", "email_status": "verified",
                "provider": "apollo",
            }]},
            cached(12),
        )
        self.assertEqual(founder["match_status"], "matched")
        self.assertEqual(founder["primary_email_type"], "founder_or_exec")

        unmatched = select_job_contact(
            listing(),
            {"domain": DOMAIN, "candidates": [{
                "name": "Maya Sen", "title": "Hiring Manager",
                "email": f"maya@{DOMAIN}", "provider": "jd_direct",
            }]},
            cached(80, mx_valid=None),
        )
        self.assertEqual(unmatched["match_status"], "verify_email")
        self.assertEqual(unmatched["primary_email_type"], "none")

        # Winning contact's own provider (not the last iterated candidate) governs email_sources attachment.
        ev_res = select_job_contact(
            listing(),
            {"domain": DOMAIN, "manager_names": ["Maya Sen", "Sam Lee"], "candidates": [
                {"name": "Maya Sen", "title": "Head of Engineering",
                 "email": f"maya@{DOMAIN}", "email_status": "verified", "provider": "site_crawl"},
                {"name": "Sam Lee", "title": "Head of Engineering",
                 "email": f"sam@{DOMAIN}", "email_status": "verified", "provider": "apollo"},
            ]},
            cached(80, discovery={"email_sources": {
                f"maya@{DOMAIN}": f"https://{DOMAIN}/team",
                f"sam@{DOMAIN}": f"https://{DOMAIN}/other",
            }}),
        )
        by_email = {c["primary_email"]: c for c in [ev_res, *ev_res["additional_contacts"]]}
        self.assertIn(f"https://{DOMAIN}/team", by_email[f"maya@{DOMAIN}"]["match_evidence"])
        self.assertNotIn(f"https://{DOMAIN}/other", by_email[f"sam@{DOMAIN}"]["match_evidence"])

    def test_select_job_contact_merges_trusted_provider_verdicts_across_duplicates(self):
        from contact_matching import select_job_contact

        # Trusted provider "verified" upgrades jd_direct mx_valid without displacing jd_direct priority/type.
        upgraded = select_job_contact(
            listing(),
            {"domain": DOMAIN, "candidates": [{
                "name": "Maya Sen", "title": "Hiring Manager",
                "email": f"maya@{DOMAIN}", "provider": "jd_direct",
            }]},
            cached(80, alt_contacts=[{
                "name": "Maya Sen", "title": "VP Sales",
                "email": f"maya@{DOMAIN}", "email_status": "verified", "provider": "hunter",
            }]),
        )
        self.assertEqual(upgraded["match_status"], "matched")
        self.assertEqual(upgraded["source_provider"], "jd_direct")
        self.assertEqual(upgraded["primary_email_type"], "hiring_manager_jd")
        self.assertEqual(upgraded["primary_email_verified"], "verified")
        self.assertEqual(upgraded["confidence"], "high")

        # Any trusted provider "invalid" overrides both jd_direct and another provider's "verified".
        rejected = select_job_contact(
            listing(),
            {"domain": DOMAIN, "candidates": [{
                "name": "Maya Sen", "title": "Hiring Manager",
                "email": f"maya@{DOMAIN}", "provider": "jd_direct",
            }]},
            cached(80, alt_contacts=[
                {"name": "Maya Sen", "title": "Head of Engineering",
                 "email": f"maya@{DOMAIN}", "email_status": "verified", "provider": "apollo"},
                {"name": "Maya Sen", "title": "VP Sales",
                 "email": f"maya@{DOMAIN}", "email_status": "invalid", "provider": "hunter"},
            ]),
        )
        self.assertEqual(rejected["match_status"], "missing_contact")
        self.assertIsNone(rejected["primary_email"])

    def test_select_job_contact_manual_override_hiring_manager_and_safety_guards(self):
        from contact_matching import select_job_contact

        manual = select_job_contact(
            listing(),
            {"domain": DOMAIN},
            cached(
                80, manual_override=True,
                primary_name="Maya Sen", primary_title="Hiring Manager",
                primary_email=f"maya@{DOMAIN}", primary_email_verified="verified",
                source_provider="apollo",
            ),
        )
        self.assertEqual(manual["match_status"], "matched")
        self.assertEqual(manual["source_provider"], "manual")
        self.assertEqual(manual["primary_email_type"], "direct_named")
        self.assertEqual(manual["primary_email"], f"maya@{DOMAIN}")

        # Unknown headcount preserves match_status=missing_headcount and primary_email=None,
        # while surfacing an explicit JD hiring manager in review_email (no fabricated headcount).
        unknown_role = select_job_contact(
            listing(),
            {"domain": DOMAIN, "candidates": [{
                "name": "Maya Sen", "title": "Hiring Manager",
                "email": f"maya@{DOMAIN}", "email_status": "verified", "provider": "jd_direct",
            }]},
            cached(None),
        )
        self.assertEqual(unknown_role["match_status"], "missing_headcount")
        self.assertIsNone(unknown_role["primary_email"])
        self.assertEqual(unknown_role["review_email"], f"maya@{DOMAIN}")
        self.assertEqual(unknown_role["primary_title"], "Hiring Manager")

        # Non-dict discovery.checks / email_sources and mixed-case domain do not break matching.
        robust = select_job_contact(
            listing(),
            {"domain": DOMAIN.upper(), "candidates": [{
                "name": "Maya Sen", "title": "Hiring Manager",
                "email": f"maya@careers.{DOMAIN}", "provider": "jd_direct",
            }]},
            cached(80, mx_valid=False, discovery={
                "checks": None, "email_sources": "bad",
                "mx_hosts": {f"careers.{DOMAIN}": True},
            }),
        )
        self.assertEqual(robust["match_status"], "matched")
        self.assertEqual(robust["primary_email_verified"], "mx_valid")

    def test_matching_precision_names_hr_openings_and_getprospect_verdict(self):
        from contact_matching import (
            _looks_like_person_name, department_match, select_job_contact,
            published_name_matches,
        )
        for real_name in ("Rachel Green", "Meet Shah", "A. Kumar", "Liam McDonald", "Claire DeLuca"):
            self.assertTrue(_looks_like_person_name(real_name), real_name)
        for junk in ("Read More", "Home Page", "Green Energy", "Power Grid"):
            self.assertFalse(_looks_like_person_name(junk), junk)
        # Weak terms and peer IC managers do not trigger false department_match hits.
        self.assertFalse(department_match("Head of Legal", ["Regional"]))
        self.assertFalse(department_match("Account Manager", ["Sales"]))
        self.assertFalse(department_match("Senior Product Manager", ["Product"]))
        # Environment maps to Sustainability, not EHS.
        self.assertTrue(department_match("Head of Environmental Strategy", ["Sustainability"]))
        self.assertFalse(department_match("Head of Environment", ["EHS"]))
        self.assertTrue(department_match("Chief Sustainability Officer", ["Sustainability"]))
        self.assertTrue(department_match("Head of R&D", ["R&D"]))
        # HR openings allow VP People / CHRO while still blocking IC recruiters.
        hr_co = cached(120, primary_name="Nora Berg", primary_title="VP of People",
                       primary_email=f"nora@{DOMAIN}", primary_email_verified="verified",
                       source_provider="apollo")
        hr_dec = select_job_contact(listing(title="Talent Acquisition Manager", department="HR"), {"domain": DOMAIN}, hr_co)
        self.assertEqual(hr_dec["match_status"], "department_lead")
        self.assertEqual(hr_dec["review_email"], f"nora@{DOMAIN}")
        # GetProspect verdict promotes JD candidate without company-level checks dict.
        gp_dec = select_job_contact(
            listing(),
            {"domain": DOMAIN, "candidates": [
                {"name": "Maya Sen", "title": "Hiring Manager", "email": f"maya@{DOMAIN}", "provider": "jd_direct"},
                {"name": "Maya Sen", "title": "Hiring Manager", "email": f"maya@{DOMAIN}", "email_status": "verified", "provider": "getprospect"},
            ]},
            cached(80),
        )
        self.assertEqual(gp_dec["match_status"], "matched")
        self.assertEqual(gp_dec["primary_email_verified"], "verified")
        # published_name_matches handles first_last and flast.
        found = list(published_name_matches(DOMAIN, [{"name": "Alice Martin", "title": "Founder"}], [f"amartin@{DOMAIN}"], []))
        self.assertEqual([p["email"] for p in found], [f"amartin@{DOMAIN}"])

    def test_select_company_contact_uses_subdomain_mx_hosts(self):
        from contact_matching import select_company_contact

        cands = [
            {"name": "Dead Sub", "title": "Head of Engineering",
             "email": f"dead@bad.{DOMAIN}", "provider": "apollo"},
            {"name": "Live Sub", "title": "Head of Engineering",
             "email": f"live@careers.{DOMAIN}", "provider": "apollo"},
        ]
        out = select_company_contact(
            "mid_30_300", "hiring_manager", False, cands,
            site_info={"departments": ["Engineering"]},
            mx_valid=False, domain=DOMAIN,
            mx_hosts={f"bad.{DOMAIN}": False, f"careers.{DOMAIN}": True},
        )
        self.assertEqual(out["primary_email"], f"live@careers.{DOMAIN}")
        self.assertEqual(out["primary_email_verified"], "mx_valid")
        self.assertIsNone(next(a for a in out["alt_contacts"] if a["name"] == "Dead Sub")["email"])

    def test_priority_summary_metrics_reconciles_verified_matched_vs_review(self):
        import outreach_priority as op

        rows = [
            {"source_table": "jobs", "job_id": 1, "domain": "tiny.io", "company_name": "Tiny",
             "employee_count": 10, "size_bucket": "startup_lt30", "target_role": "founder",
             "match_status": "matched", "primary_email": "f@tiny.io",
             "primary_title": "Co-Founder", "primary_email_verified": "verified", "confidence": "high"},
            {"source_table": "jobs", "job_id": 2, "domain": "big.io", "company_name": "Big",
             "employee_count": 200, "size_bucket": "mid_30_300", "target_role": "hiring_manager",
             "match_status": "department_lead", "review_email": "d@big.io",
             "primary_title": "Head of Engineering", "primary_email_verified": "verified", "confidence": "low"},
            {"source_table": "jobs", "job_id": 3, "domain": "big.io", "company_name": "Big",
             "employee_count": 200, "size_bucket": "mid_30_300", "target_role": "hiring_manager",
             "match_status": "job_lead", "review_email": "j@big.io",
             "primary_title": "Section Manager", "primary_email_verified": "verified", "confidence": "low"},
        ]
        metrics = op.priority_summary_metrics(op.build_priority_queue(rows))
        self.assertEqual(metrics["email_status_counts"]["verified"], 3)
        self.assertEqual(metrics["verified_matched_count"], 1)
        self.assertEqual(metrics["verified_review_count"], 2)

    def test_hyphenated_apostrophe_names_provenance_restricted_and_aliases(self):
        from contact_matching import (
            _JOB_FUNCTIONS, _contact_name, _looks_like_person_name,
            department_match, extract_jd_contacts, founders_by_domain,
            select_company_contact, select_job_contact,
        )
        import enrichment_report as report

        # Segmented hyphenated and apostrophe names (<= 28 chars per token).
        for nm in ("Anne-Marie Dupont", "Liam O'Connor", "Jean-Luc Picard", "Mara Al-Mansoor", "Elena O’Brien"):
            self.assertTrue(_looks_like_person_name(nm), nm)
        self.assertFalse(_looks_like_person_name("A" * 29 + " Smith"))
        self.assertFalse(_looks_like_person_name("Alice- Smith"))
        self.assertEqual(_contact_name("Contact Anne-Marie Dupont, am@northgrid.io", "am@northgrid.io"), "Anne-Marie Dupont")

        # select_company_contact preserves validated source_url and truncated evidence on alt_contacts.
        picked = select_company_contact(
            "mid_30_300", "hiring_manager", False,
            [
                {"name": "Alice Martin", "title": "Head of Engineering", "email": "alice@northgrid.io",
                 "provider": "site_crawl", "source_url": f"https://{DOMAIN}/team", "evidence": "Leads grid eng"},
                {"name": "Bob Lee", "title": "Head of Sales", "email": "bob@northgrid.io",
                 "provider": "site_crawl", "source_url": f"https://{DOMAIN}/sales", "evidence": "E" * 250},
                {"name": "Bad Url", "title": "Head of Legal", "email": "bad@northgrid.io",
                 "provider": "site_crawl", "source_url": "javascript:alert(1)"},
            ],
            site_info={"departments": ["Engineering"]}, mx_valid=True, domain=DOMAIN,
        )
        alts = {a["email"]: a for a in picked["alt_contacts"]}
        self.assertEqual(alts["bob@northgrid.io"]["source_url"], f"https://{DOMAIN}/sales")
        self.assertEqual(len(alts["bob@northgrid.io"]["evidence"]), 200)
        self.assertNotIn("source_url", alts["bad@northgrid.io"])

        # Restricted clause does not poison HM as recruiter; only recruiter-adjacent LinkedIn dropped.
        jd = extract_jd_contacts(
            "Hiring manager: Alice Martin, no recruitment agencies, alice@northgrid.io\n"
            "https://www.linkedin.com/in/alice-martin\n"
            "Recruiter: Jo Lin, jo@northgrid.io\n"
            "https://www.linkedin.com/in/jo-lin",
            DOMAIN,
        )
        self.assertTrue(jd["restricted"])
        self.assertEqual(jd["candidates"][0]["title"], "Hiring Manager")
        self.assertEqual(jd["linkedin_urls"], ["https://www.linkedin.com/in/alice-martin"])

        # HTML recruiter block drops only recruiter's anchor.
        jd_html = extract_jd_contacts(
            '<p>Recruiter: Jo Lin jo@northgrid.io <a href="https://www.linkedin.com/in/jo-lin">LI</a></p>'
            '<p>Hiring Manager: Maya Sen maya@northgrid.io <a href="https://www.linkedin.com/in/maya-sen">LI</a></p>',
            DOMAIN,
        )
        self.assertEqual(jd_html["linkedin_urls"], ["https://www.linkedin.com/in/maya-sen"])

        # founders_by_domain skips restricted JD rows.
        found = founders_by_domain([
            {"domain": DOMAIN, "restricted": True, "candidates": [{"email": "f1@northgrid.io", "title": "Founder"}]},
            {"domain": DOMAIN, "restricted": False, "candidates": [{"email": "f2@northgrid.io", "title": "Founder"}]},
        ])
        self.assertEqual([c["email"] for c in found[DOMAIN]], ["f2@northgrid.io"])

        # _JOB_FUNCTIONS canonical tokens + extended executive titles + dual-hat VP.
        for dept_name, _ in _JOB_FUNCTIONS:
            self.assertTrue(department_match(f"Head of {dept_name}", [dept_name]), dept_name)
        for title, wanted in [
            ("Head of Cybersecurity", ["IT"]),
            ("Head of DevOps", ["Engineering"]),
            ("Head of Machine Learning", ["Data"]),
            ("Head of Construction", ["Civil Engineering"]),
            ("Head of Health & Safety", ["EHS"]),
            ("Head of Environment", ["Sustainability"]),
            ("SVP Engineering", ["Engineering"]),
            ("EVP Sales", ["Sales"]),
            ("CIO", ["IT"]),
            ("CISO", ["IT"]),
            ("CPO", ["Product"]),
            ("CSO", ["Sales"]),
            ("VP Engineering & Sales", ["Engineering"]),
            ("VP Engineering & Sales", ["Sales"]),
        ]:
            if title not in {"CPO", "CSO"}:
                self.assertTrue(department_match(title, wanted), (title, wanted))
        from contact_matching import role_category
        for exec_t in ("SVP Engineering", "EVP Sales", "CIO", "CPO", "CSO", "CISO"):
            self.assertEqual(role_category(exec_t), "dept_head", exec_t)
        self.assertFalse(department_match("Data Engineering Manager", ["Engineering"]))

        # manual_override matches non-"Hiring Manager" leadership titles.
        manual_head = select_job_contact(
            listing(), {"domain": DOMAIN},
            cached(80, manual_override=True, primary_name="Alice Martin",
                   primary_title="Head of Engineering", primary_email="alice@northgrid.io",
                   primary_email_verified="verified"),
        )
        self.assertEqual(manual_head["match_status"], "matched")
        self.assertEqual(manual_head["primary_email"], "alice@northgrid.io")

        # enrichment_report keeps highest-priority row per domain and excludes restricted from matches.
        doc = report.build_report_html([
            {"source_table": "jobs", "job_id": "1", "domain": DOMAIN, "employee_count": "80",
             "target_role": "hiring_manager", "match_status": "matched", "primary_email": "alice@northgrid.io",
             "primary_email_verified": "verified", "primary_email_type": "hiring_manager_jd", "mx_valid": "True"},
            {"source_table": "jobs", "job_id": "2", "domain": DOMAIN, "employee_count": "80",
             "target_role": "hiring_manager", "match_status": "matched", "primary_email": "bob@northgrid.io",
             "primary_email_verified": "verified", "primary_email_type": "hiring_manager_jd",
             "restricted": "true", "mx_valid": "False"},
        ])
        self.assertIn("1 distinct target addresses", doc)
        self.assertIn("1 verified and unrestricted", doc)
