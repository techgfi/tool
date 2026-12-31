"""Offline discovery from linked employer pages. No external services."""

import unittest
from unittest.mock import patch, MagicMock

import contact_enrichment as ce


class TargetedDiscoveryTests(unittest.TestCase):
    root = "https://northgrid.io"

    def crawl(self, pages, **kwargs):
        calls = []

        def fetch(session, url, **options):
            calls.append(url)
            self.assertIn("robot_cache", options)
            self.assertEqual(options["domain"], "northgrid.io")
            self.assertIsNotNone(options["deadline"])
            return url, pages.get(url.removeprefix(self.root))

        with patch.object(ce, "_safe_get", side_effect=fetch), patch.object(
            ce, "_resolve_public_ips", return_value=["93.184.216.34"]
        ):
            site = ce.crawl_company_site("northgrid.io", self.root, **kwargs)
        self.assertLessEqual(len(calls), ce.MAX_PAGES_PER_DOMAIN)
        return site, calls

    def test_directory_buried_on_about_page_finds_founders(self):
        site, calls = self.crawl({
            "/": '<a href="/company/about-us/">About us</a>',
            "/company/about-us/": '<a href="our-founders/?tracking=1">Our founders</a>',
            "/company/about-us/our-founders/": """
              <div><h3>Maya West</h3><p>Co-Founder</p><a href="mailto:maya@northgrid.io">Email</a></div>
              <div><h3>Alex Park</h3><p>Co-Founder</p><a href="mailto:alex@northgrid.io">Email</a></div>
              <a href="/company/about-us/">About</a>""",
        })
        self.assertEqual({p['email'] for p in site['people']}, {'maya@northgrid.io', 'alex@northgrid.io'})
        self.assertEqual(site["email_sources"]["maya@northgrid.io"], self.root + "/company/about-us/our-founders/")
        self.assertEqual(len(set(calls)), len(calls))

    def test_sitemap_selects_named_person_and_correct_team_without_following_external_links(self):
        links = ["/team/employee-" + str(i) for i in range(40)]
        links.extend(["/news/maya-west", "/people/maya-west", "/teams/electrical-engineering"])
        sitemap = "".join(f"<loc>{self.root}{link}</loc>" for link in links)
        site, calls = self.crawl({
            "/": "<div>Welcome</div>",
            "/sitemap.xml": sitemap + "<loc>https://foreign.io/people/maya-west</loc>",
            "/people/maya-west": "<div><h3>Maya West</h3><p>Director of Electrical Engineering</p>"
                                  "<a href='mailto:maya.west@northgrid.io'>Email</a></div>",
        }, manager_names=["Maya West"], departments=["Electrical Engineering"])
        self.assertEqual(calls[2:4], [self.root + "/people/maya-west", self.root + "/teams/electrical-engineering"])
        self.assertTrue(all(url.startswith(self.root + "/") and "/news/" not in url for url in calls))
        self.assertIn("maya.west@northgrid.io", site["emails"])

    def test_default_live_mode_never_initializes_provider_or_ledger(self):
        db = MagicMock()
        with patch.object(ce, "CreditTracker", side_effect=AssertionError("paid ledger accessed")), \
                patch.object(ce, "load_live_jobs", return_value=[]), \
                patch.object(ce, "load_existing_company_contacts", return_value={}), \
                patch.object(ce, "load_raw_descriptions", return_value={}), patch("builtins.print"):
            result = ce.run_pipeline(ce.parse_args([]), db=db)
        self.assertEqual(result["credits_spent_this_run"], {})
        self.assertFalse(any(result["providers_enabled"].values()))


class CreditAndCacheTests(unittest.TestCase):
    def enrich(self, site, apollo=None, snov=None, **info):
        return ce.enrich_company(
            "northgrid.io",
            {"company_name": "Northgrid", "company_website": "https://northgrid.io",
             "source_table": "jobs", "jobs_30d": 1, "departments": {"Engineering"}, **info},
            apollo, None, snov, precomputed_mx=(True, None), precomputed_site=site,
            precomputed_wikidata={},
        )

    def test_conflicting_apollo_lookup_stops_before_search_and_is_recorded(self):
        session = MagicMock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = {
            "is_logged_in": True, "organization": {"estimated_num_employees": 2},
        }
        tracker = ce.CreditTracker(limits={"apollo": 5})
        provider = ce.ApolloProvider("fake", tracker, session)
        row = self.enrich({}, apollo=provider, listing_bands={(11, 50)})
        self.assertEqual(tracker.run_spend["apollo"], 1)
        session.post.assert_not_called()
        self.assertEqual(row["headcount_source"], "conflict")
        self.assertEqual(row["discovery"]["headcount_claims"]["apollo"], [2])
        self.assertTrue(row["discovery"]["paid_attempted_at"])

    def test_cached_count_must_agree_with_fresh_band(self):
        prior = {"employee_count": 50, "headcount_source": "apollo"}
        # Authoritative JSON-LD band (structured_size_bands) conflicts with cached Apollo count; unsplit size_bands is weak prose.
        row = self.enrich({"size_bands": [(1, 10)], "structured_size_bands": [(1, 10)]}, existing=prior)
        self.assertEqual(row["target_role"], "unknown")
        self.assertEqual(row["headcount_source"], "conflict")
        row = self.enrich({"employee_count": 50, "headcount_source": "site_text"}, existing=prior)
        self.assertEqual(row["headcount_source"], "apollo")

    def test_snov_resolves_only_consistent_bands(self):
        for count, role in [(34, "hiring_manager"), (2, "unknown")]:
            provider = MagicMock(disabled=False)
            provider.enrich.return_value = (count, [])
            row = self.enrich({}, snov=provider, listing_bands={(11, 50)})
            self.assertEqual(row["target_role"], role)
            self.assertEqual(row["discovery"]["headcount_claims"]["snov"], [count])

    def test_unverified_join_and_recruiter_never_become_confirmed_cache_hits(self):
        email = "maya.west@northgrid.io"
        site = {"employee_count": 12, "headcount_source": "jsonld",
                "people": [{"name": "Maya West", "title": "Founder"}], "emails": [email],
                "email_sources": {email: "https://northgrid.io/about"}}
        row = self.enrich(site)
        self.assertEqual(row["primary_email_verified"], "unverified")
        decision = ce.select_job_contact({}, {"domain": "northgrid.io"}, row)
        self.assertIn("https://northgrid.io/about", decision["match_evidence"])
        self.assertIsNone(decision["primary_email"])
        filtered = self.enrich(site, existing=row, blocked_emails={email})
        self.assertFalse(any(p.get("email") for p in ce.company_candidates(filtered)))

    def test_spaced_email_does_not_absorb_next_sentence(self):
        self.assertEqual(ce._deobfuscate_line("Email jane [at] northgrid [dot] io. Please apply."),
                         "Email jane@northgrid.io. Please apply.")


class FounderProfileTests(unittest.TestCase):
    def test_follow_founder_profile_outside_team_directory(self):
        pages = ce._CompanyPages("https://northgrid.io", "northgrid.io")
        pages.prioritize_profiles([{"name": "Maya West", "title": "Co-Founder"}])
        pages.links('<a href="/bio/maya-west">Read bio</a><a href="/team">Team</a>',
                    "https://northgrid.io/about", 2)
        self.assertEqual(pages.pop()[2], "https://northgrid.io/bio/maya-west")


class Phase2IntegrationTests(unittest.TestCase):
    def test_crawl_extracts_next_data_skips_dup_spa_shells_and_follows_sitemapindex(self):
        import json
        root = "https://modernspaco.io"
        next_payload = {
            "buildId": "abc123",
            "props": {
                "pageProps": {
                    "team": [
                        {"name": "Elena Rostova", "title": "Co-Founder & CEO", "email": "elena@modernspaco.io"},
                        {"name": "Nora Lind", "title": "Talent Acquisition Lead", "email": "nora@modernspaco.io"},
                    ]
                }
            },
        }
        home_html = (
            '<html><head></head><body><div id="__next"></div>'
            f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_payload)}</script>'
            '</body></html>'
        )
        sitemap_index = (
            "<sitemapindex>"
            f"<sitemap><loc>{root}/blog-sitemap.xml</loc></sitemap>"
            f"<sitemap><loc>{root}/page-sitemap.xml</loc></sitemap>"
            "</sitemapindex>"
        )
        page_sitemap = f"<urlset><url><loc>{root}/om-oss</loc></url></urlset>"
        fetched = []

        def fetch(session, url, **opts):
            fetched.append(url)
            if url == f"{root}/":
                return url, home_html
            if url == f"{root}/sitemap.xml":
                return url, sitemap_index
            if url == f"{root}/page-sitemap.xml":
                return url, page_sitemap
            if url == f"{root}/om-oss":
                return url, "<html><body><h1>Om oss</h1><p>We are a team of 18 employees.</p></body></html>"
            return url, home_html  # identical SPA fallback shell

        cms_result = {
            "people": [{"name": "Viktor Holm", "title": "Co-Founder & CTO", "email": "viktor@modernspaco.io",
                        "email_status": "unverified", "linkedin_url": None, "provider": "spa_next_data_route",
                        "source_url": f"{root}/_next/data/abc123/about.json", "evidence": "Co-Founder"}],
            "excluded_people": [], "emails": ["viktor@modernspaco.io"],
            "email_sources": {"viktor@modernspaco.io": f"{root}/_next/data/abc123/about.json"},
            "company_linkedin_url": None, "headcount_claims": [], "size_bands": [],
            "build_id": "abc123", "cms_hints": ["nextjs"], "payload_types": ["next_data_route"],
            "requests_made": 1, "statuses": {},
        }
        with patch.object(ce, "_safe_get", side_effect=fetch), \
             patch.object(ce, "is_safe_public_url", return_value=True), \
             patch.object(ce, "probe_spa_cms", return_value=cms_result):
            site = ce.crawl_company_site("modernspaco.io", root, company_name="ModernSpaCo")

        # Duplicate SPA shells stop early, blog sitemap is skipped, and Next.js + Nordic path work.
        self.assertIn(f"{root}/page-sitemap.xml", fetched)
        self.assertNotIn(f"{root}/blog-sitemap.xml", fetched)
        self.assertIn(f"{root}/om-oss", fetched)
        self.assertEqual(site["employee_count"], 18)
        self.assertEqual({p["email"] for p in site["people"]}, {"elena@modernspaco.io", "viktor@modernspaco.io"})
        self.assertIn("nora@modernspaco.io", site["excluded_emails"])

    def test_governance_management_path_extracts_people_and_stale_wikidata_emits_floor_band(self):
        root = "https://windcorp.example"
        mgmt_html = """
        <section>
          <article class="card"><h5>Henrik Andersen</h5><p>Chief Executive Officer</p></article>
        </section>
        """
        with patch.object(ce, "_safe_get", side_effect=lambda s, u, **o: (u, mgmt_html if "our-management" in u else f'<a href="/en/about/our-governance/our-management">Management</a>')), \
             patch.object(ce, "is_safe_public_url", return_value=True):
            site = ce.crawl_company_site("windcorp.example", root, company_name="WindCorp")
        self.assertIn("Henrik Andersen", {p["name"] for p in site["people"]})

        # 3-5 yr old large (>=200) Wikidata P1128 stays None for exact count, emits conservative (30, 5_000_000) floor.
        import datetime
        stale_year = datetime.date.today().year - 4
        stale_claims = {
            "P1128": [{
                "rank": "normal",
                "mainsnak": {"datavalue": {"value": {"amount": "+29000"}}},
                "qualifiers": {"P585": [{"datavalue": {"value": {"time": f"+{stale_year}-01-01T00:00:00Z"}}}]},
            }]
        }
        self.assertIsNone(ce._wikidata_best_headcount(stale_claims))
        self.assertEqual(ce._wikidata_stale_headcount_bands(stale_claims), [(30, 5_000_000)])

    def test_free_headcount_conflict_blocks_paid_and_open_role_floor_maps_to_listing_range(self):
        site_floor = {
            "free_headcount": {
                "claims": [{"source": "open_role_floor", "source_url": None, "count": None,
                            "min": 35, "max": 5_000_000, "raw_text": "35 open roles", "status": "ok"}],
                "headcount_claims": [], "size_bands": [(35, 5_000_000)],
                "source_statuses": {"open_role_floor": "ok"},
            }
        }
        info = {"company_name": "BigCo", "company_website": "https://bigco.io",
                "source_table": "jobs", "jobs_30d": 35, "departments": {"Engineering"}}
        row = ce.enrich_company("bigco.io", info, None, None, None, precomputed_mx=(True, None),
                                precomputed_site=site_floor, precomputed_wikidata={})
        self.assertIsNone(row["employee_count"])
        self.assertEqual(row["headcount_source"], "listing_range")
        self.assertEqual(row["target_role"], "hiring_manager")
        self.assertEqual(row["discovery"]["employee_min"], 35)
        self.assertEqual(row["discovery"]["employee_max"], 5_000_000)

        # Conflicting exact count blocks paid calls.
        apollo = MagicMock(disabled=False)
        site_conflict = {
            "free_headcount": {
                "claims": [{"source": "open_role_floor", "source_url": None, "count": None,
                            "min": 35, "max": 5_000_000, "raw_text": "35 open roles", "status": "ok"},
                           {"source": "wikipedia", "source_url": "https://en.wikipedia.org/wiki/BigCo",
                            "count": 12, "min": None, "max": None, "raw_text": "12", "status": "ok"}],
                "headcount_claims": [12], "size_bands": [(35, 5_000_000)],
                "source_statuses": {"open_role_floor": "ok", "wikipedia": "ok"},
            }
        }
        row_c = ce.enrich_company("bigco.io", info, apollo, None, None, precomputed_mx=(True, None),
                                  precomputed_site=site_conflict, precomputed_wikidata={})
        self.assertEqual(row_c["headcount_source"], "conflict")
        self.assertEqual(row_c["target_role"], "unknown")
        apollo.enrich.assert_not_called()

    def test_web_discovery_recruiter_quarantine_source_url_and_unverified_review_only(self):
        src_url = "https://github.com/northgrid"
        web_site = {
            "employee_count": 12, "headcount_source": "jsonld",
            "web_discovery": {
                "people": [{
                    "name": "Maya West", "title": "Co-Founder", "email": "maya@northgrid.io",
                    "email_status": "unverified", "linkedin_url": None,
                    "provider": "github_public", "source_url": src_url, "evidence": "Org founder",
                }],
                "excluded_people": [{
                    "name": "Sam HR", "title": "Recruiter", "email": "sam@northgrid.io",
                    "email_status": "unverified", "linkedin_url": None,
                    "provider": "web_search", "source_url": "https://northgrid.io/careers", "evidence": "Recruiter",
                }],
                "excluded_emails": ["sam@northgrid.io"],
                "emails": ["maya@northgrid.io"],
                "email_sources": {"maya@northgrid.io": src_url},
                "statuses": {"github": "ok"},
            },
        }
        info = {"company_name": "Northgrid", "company_website": "https://northgrid.io",
                "source_table": "jobs", "jobs_30d": 1, "departments": {"Engineering"}}
        row = ce.enrich_company("northgrid.io", info, None, None, None, precomputed_mx=(True, None),
                                precomputed_site=web_site, precomputed_wikidata={})
        self.assertIn("sam@northgrid.io", row["discovery"]["blocked_emails"])
        self.assertEqual(row["primary_email"], "maya@northgrid.io")
        self.assertEqual(row["primary_email_verified"], "unverified")
        decision = ce.select_job_contact({"title": "Engineer"}, {"domain": "northgrid.io"}, row)
        self.assertIsNone(decision["primary_email"])
        self.assertEqual(decision["review_email"], "maya@northgrid.io")
        self.assertIn(src_url, decision["match_evidence"])

    def test_llm_jd_does_not_leak_across_jobs_and_founder_first_name_match_stays_review(self):
        from contact_matching import company_candidates, published_name_matches
        row = {
            "primary_name": "Bob Manager", "primary_title": "Hiring Manager",
            "primary_email": "bob@northgrid.io", "primary_email_verified": "verified",
            "source_provider": "llm_jd", "alt_contacts": [],
        }
        self.assertEqual(company_candidates(row), [])

        matches = list(published_name_matches(
            "kritsnam.io",
            [{"name": "Karan Patel", "title": "Co-Founder"}, {"name": "Anu Rao", "title": "Co-Founder"}],
            ["karan@kritsnam.io"],
            (),
            allow_founder_first_name=True,
        ))
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["email"], "karan@kritsnam.io")
        self.assertEqual(matches[0]["email_status"], "unverified")
        # Default False stays strict.
        self.assertEqual(list(published_name_matches(
            "kritsnam.io", [{"name": "Karan Patel", "title": "Co-Founder"}], ["karan@kritsnam.io"], (),
        )), [])

    def test_snapshot_priority_summary_has_zero_pii_and_writes_local_priority_csvs(self):
        import json, os, tempfile
        jobs = [{
            "id": 1, "source_table": "jobs", "job_id": 1, "title": "Backend Engineer",
            "company_name": "SunLeaf", "company_website": "https://sunleaf.io",
            "department": "Engineering", "published_at": "2026-12-20",
            "company_description": "We are a team of 12 people.",
        }]
        descs = {("jobs", 1): "Founder: Priya Nair, priya@sunleaf.io"}
        existing = [{"domain": "sunleaf.io", "company_name": "SunLeaf", "employee_count": 12,
                     "headcount_source": "jsonld", "mx_valid": True, "enriched_at": "2026-12-20T00:00:00+00:00"}]
        with tempfile.TemporaryDirectory() as td:
            p_csv = os.path.join(td, "priority.csv")
            g_csv = os.path.join(td, "gaps.csv")
            with patch.object(ce, "check_mx_details", return_value=(True, "Google Workspace", [])):
                _, _, summary = ce.enrich_from_snapshot(
                    jobs, raw_descs=descs, existing=existing,
                    skip_site_crawl=True, skip_wikidata=True,
                    priority_csv_out=p_csv, priority_gaps_csv_out=g_csv,
                )
            self.assertTrue(os.path.exists(p_csv))
            self.assertTrue(os.path.exists(g_csv))
        dumped = json.dumps(summary).lower()
        self.assertNotIn("priya@sunleaf.io", dumped)
        self.assertNotIn("priya nair", dumped)
        self.assertEqual(summary["priority"]["actionable_count"], 1)
        self.assertFalse(any(summary["providers_enabled"].values()))

    def test_cli_defaults_keep_free_layers_on_and_paid_off(self):
        args = ce.parse_args([])
        self.assertTrue(args.skip_paid)
        self.assertFalse(args.skip_free_headcount)
        self.assertFalse(args.skip_web_discovery)
        self.assertFalse(args.skip_llm)

    def test_link_listing_contacts_preserves_preexisting_blocked_emails(self):
        from contact_matching import link_listing_contacts
        openings = [
            ({}, {"domain": "acme.se", "candidates": [], "blocked_emails": {"sofia.lind@acme.se"}}),
            ({}, {"domain": "acme.se", "candidates": [
                {"name": "Sofia Lind", "title": "Hiring Manager", "email": "sofia.lind@acme.se", "provider": "jd_direct"}
            ]}),
        ]
        link_listing_contacts(openings)
        self.assertIn("sofia.lind@acme.se", openings[0][1]["blocked_emails"])
        self.assertIn("sofia.lind@acme.se", openings[1][1]["blocked_emails"])

    def test_skip_free_headcount_and_web_discovery_flags_are_honored_together(self):
        jobs = [{
            "id": 1, "source_table": "jobs", "job_id": 1, "title": "Engineer",
            "company_name": "QuietCo", "company_website": "https://quiet.io",
            "department": "Engineering", "published_at": "2026-12-20",
        }]
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "lookup_free_headcount", side_effect=AssertionError("free_headcount must be skipped")), \
             patch.object(ce, "discover_web_contacts", side_effect=AssertionError("web_discovery must be skipped")):
            ce.enrich_from_snapshot(jobs, skip_site_crawl=True, skip_wikidata=True)
