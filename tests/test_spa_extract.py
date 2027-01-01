"""Comprehensive offline unit tests for spa_extract.py."""

from __future__ import annotations

import html as html_lib
import json
import unittest
from unittest.mock import MagicMock

import spa_extract as se


class NextJsPagesTests(unittest.TestCase):
    def test_extracts_build_id_multiple_cofounders_dept_head_headcount_and_excludes_hr(self):
        payload = {
            "buildId": "bld_2026-12-30.1",
            "page": "/about",
            "props": {
                "pageProps": {
                    "company": {
                        "name": "Northgrid",
                        "employeeCount": 24,
                        "linkedinUrl": "https://www.linkedin.com/company/northgrid",
                        "description": "Reach us at hello [at] northgrid [dot] io.",
                    },
                    "founders": [
                        {
                            "name": "Maya West",
                            "jobTitle": ["Co-Founder", "Chief Executive Officer"],
                            "email": "maya@northgrid.io",
                            "social": {"linkedin": "https://linkedin.com/in/maya-west"},
                        },
                        {
                            "name": "Alex Park",
                            "linkedin": "https://de.linkedin.com/in/alex-park",
                        },
                    ],
                    "team": [
                        {
                            "firstName": "Rohan",
                            "lastName": "Kulkarni",
                            "role": "Head of Electrical Engineering",
                            "contact": {"email": "rohan\\u0040northgrid.io"},
                        },
                        {
                            "name": "Nina Shah",
                            "role": "Talent Acquisition Lead",
                            "email": "nina@northgrid.io",
                        },
                        {
                            "name": "Sam Lee",
                            "role": "Head of Product",
                            "email": "privacy@northgrid.io",
                        },
                    ],
                    "investors": [
                        {"name": "Sequoia Partner", "role": "Founder & CEO", "email": "partner@sequoia.com"}
                    ],
                    "customers": [
                        {"name": "Client Boss", "role": "VP of Operations", "company": "MegaClient"}
                    ],
                }
            },
        }
        doc = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'
        res = se.extract_spa_data(doc, "https://northgrid.io/about", domain="northgrid.io", company_name="Northgrid")

        self.assertEqual(res["build_id"], "bld_2026-12-30.1")
        self.assertIn("nextjs_pages", res["cms_hints"])
        self.assertIn("next_data", res["payload_types"])
        self.assertEqual(res["headcount_claims"], [24])
        self.assertEqual(res["company_linkedin_url"], "https://www.linkedin.com/company/northgrid")
        self.assertIn("hello@northgrid.io", res["emails"])
        self.assertNotIn("privacy@northgrid.io", res["emails"])
        self.assertNotIn("partner@sequoia.com", res["emails"])

        by_name = {p["name"]: p for p in res["people"]}
        self.assertEqual(set(by_name), {"Maya West", "Alex Park", "Rohan Kulkarni", "Sam Lee"})
        self.assertEqual(by_name["Maya West"]["role_kind"], "founder")
        self.assertEqual(by_name["Maya West"]["email"], "maya@northgrid.io")
        self.assertEqual(by_name["Maya West"]["email_status"], "unverified")
        self.assertEqual(by_name["Maya West"]["linkedin_url"], "https://www.linkedin.com/in/maya-west")
        self.assertEqual(by_name["Maya West"]["provider"], "spa_next_data")
        self.assertEqual(by_name["Maya West"]["source_url"], "https://northgrid.io/about")

        # Default title inferred strictly from founders container, zero leak from Maya.
        self.assertEqual(by_name["Alex Park"]["title"], "Founder")
        self.assertIsNone(by_name["Alex Park"]["email"])
        self.assertEqual(by_name["Alex Park"]["linkedin_url"], "https://www.linkedin.com/in/alex-park")

        # Double-escaped \u0040 deobfuscated and dept_head mapped to dept_lead.
        self.assertEqual(by_name["Rohan Kulkarni"]["email"], "rohan@northgrid.io")
        self.assertEqual(by_name["Rohan Kulkarni"]["role_kind"], "dept_lead")
        self.assertEqual(by_name["Rohan Kulkarni"]["department"], "Electrical Engineering")

        # Boilerplate privacy email never attached to person card.
        self.assertIsNone(by_name["Sam Lee"]["email"])
        self.assertEqual(by_name["Sam Lee"]["email_status"], "unknown")

        # Recruiter/HR quarantined in excluded_people, never in people or emails.
        self.assertEqual([p["name"] for p in res["excluded_people"]], ["Nina Shah"])
        self.assertEqual(res["excluded_people"][0]["role_kind"], "recruiter")
        self.assertNotIn("nina@northgrid.io", res["emails"])
        self.assertNotIn("nina@northgrid.io", res["email_sources"])

    def test_rejects_path_traversal_build_id(self):
        payload = {"buildId": "../../admin", "props": {"pageProps": {}}}
        doc = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'
        res = se.extract_spa_data(doc, "https://northgrid.io", domain="northgrid.io")
        self.assertIsNone(res["build_id"])


class NextJsRscTests(unittest.TestCase):
    def test_recovers_structured_props_and_jsx_cards_without_cross_leak(self):
        rsc_data = {
            "team": [
                {
                    "name": "Priya Nair",
                    "role": "Co-Founder & CTO",
                    "email": "priya@acme.io",
                    "linkedinUrl": "https://www.linkedin.com/in/priya-nair",
                }
            ],
            "company": {
                "description": "Company Size: 11-50 employees. Contact ops@acme.io",
            },
        }
        jsx_tree = [
            "$",
            "section",
            None,
            {
                "children": [
                    [
                        "$",
                        "div",
                        "card-1",
                        {
                            "className": "card",
                            "children": [
                                ["$", "h3", None, {"children": "Alice Smith"}],
                                ["$", "p", None, {"children": "Co-Founder"}],
                            ],
                        },
                    ],
                    [
                        "$",
                        "div",
                        "card-2",
                        {
                            "className": "card",
                            "children": [
                                ["$", "h3", None, {"children": "Bob Jones"}],
                                ["$", "p", None, {"children": "VP of Sales"}],
                                ["$", "a", None, {"href": "mailto:bob@acme.io", "children": "Email"}],
                                ["$", "a", None, {"href": "https://linkedin.com/in/bob-jones", "children": "LI"}],
                            ],
                        },
                    ],
                ]
            },
        ]
        chunk_1 = "1a:I[12345,[\"chunks/app.js\"],\"default\"]\n"
        chunk_2 = f"1b:{json.dumps(rsc_data)}\n"
        chunk_3 = f"1c:{json.dumps(jsx_tree)}\n"
        doc = (
            f"<script>(self.__next_f=self.__next_f||[]).push({json.dumps([1, chunk_1 + chunk_2])})</script>"
            f"<script>self.__next_f.push({json.dumps([1, chunk_3])})</script>"
        )
        res = se.extract_spa_data(doc, "https://acme.io/team", domain="acme.io", company_name="Acme")
        self.assertIn("nextjs_app", res["cms_hints"])
        self.assertIn("rsc_push", res["payload_types"])
        self.assertEqual(res["size_bands"], [(11, 50)])
        self.assertEqual(res["headcount_claims"], [])
        self.assertEqual(res["headcount_claims"], [])

        by_name = {p["name"]: p for p in res["people"]}
        self.assertEqual(set(by_name), {"Priya Nair", "Alice Smith", "Bob Jones"})
        self.assertEqual(by_name["Priya Nair"]["provider"], "spa_rsc")
        self.assertEqual(by_name["Priya Nair"]["email"], "priya@acme.io")
        # Alice MUST NOT inherit Bob's email or LinkedIn from the sibling card!
        self.assertIsNone(by_name["Alice Smith"]["email"])
        self.assertIsNone(by_name["Alice Smith"]["linkedin_url"])
        self.assertEqual(by_name["Bob Jones"]["email"], "bob@acme.io")
        self.assertEqual(by_name["Bob Jones"]["linkedin_url"], "https://www.linkedin.com/in/bob-jones")
        self.assertEqual(by_name["Bob Jones"]["department"], "Sales")

    def test_reassembles_split_rsc_line_across_pushes(self):
        part1 = '1b:{"team":[{"name":"Meera Iyer","role":"Founder",'
        part2 = '"email":"meera\\u0040acme.io"}]}\n'
        doc = (
            f"<script>self.__next_f.push({json.dumps([1, part1])})</script>"
            f"<script>self.__next_f.push({json.dumps([1, part2])})</script>"
        )
        res = se.extract_spa_data(doc, "https://acme.io", domain="acme.io", company_name="Acme")
        self.assertEqual(len(res["people"]), 1)
        self.assertEqual(res["people"][0]["name"], "Meera Iyer")
        self.assertEqual(res["people"][0]["email"], "meera@acme.io")


class OtherFrameworksTests(unittest.TestCase):
    def test_nuxt3_devalue_and_nuxt2_iife(self):
        devalue = [
            ["ShallowReactive", 1],
            {"data": 2},
            {"team": 3, "employeeCount": 11},
            [4, 5],
            {"name": 6, "role": 7, "email": 8},
            {"name": 9, "role": 10},
            "Clara Lind",
            "Managing Director",
            "clara@nordic.se",
            "Erik Holm",
            "CTO",
            45,
        ]
        doc3 = f'<script id="__NUXT_DATA__" type="application/json">{json.dumps(devalue)}</script>'
        res3 = se.extract_spa_data(doc3, "https://nordic.se/about", domain="nordic.se", company_name="Nordic")
        self.assertIn("nuxt_data", res3["payload_types"])
        self.assertEqual(res3["headcount_claims"], [45])
        by_name3 = {p["name"]: p for p in res3["people"]}
        self.assertEqual(by_name3["Clara Lind"]["email"], "clara@nordic.se")
        self.assertIsNone(by_name3["Erik Holm"]["email"])
        self.assertEqual(by_name3["Clara Lind"]["provider"], "spa_nuxt_data")

        doc2 = (
            "<script>window.__NUXT__=(function(a,b){return {data:[{founders:["
            "{name:a,role:'Co-Founder',email:b}]}],employeeRange:'50-200'}}"
            '("Jonas Berg","jonas@nordic.se"))</script>'
        )
        res2 = se.extract_spa_data(doc2, "https://nordic.se", domain="nordic.se", company_name="Nordic")
        self.assertIn("nuxt_state", res2["payload_types"])
        self.assertEqual(res2["size_bands"], [(50, 200)])
        self.assertEqual(res2["people"][0]["name"], "Jonas Berg")
        self.assertEqual(res2["people"][0]["email"], "jonas@nordic.se")

    def test_sveltekit_remix_astro_gatsby_and_json_island(self):
        svelte_doc = """
        <body data-sveltekit-preload-data="hover">
        <script>
          __sveltekit_ab12.start(element, {
            data: [{type: "data", data: {team: [{name: "Sora Tanaka", role: "Head of Data", email: "sora@acme.io"}]}}]
          });
        </script></body>
        """
        r_sv = se.extract_spa_data(svelte_doc, "https://acme.io", domain="acme.io", company_name="Acme")
        self.assertIn("sveltekit", r_sv["payload_types"])
        self.assertEqual(r_sv["people"][0]["name"], "Sora Tanaka")
        self.assertEqual(r_sv["people"][0]["provider"], "spa_sveltekit")

        remix_doc = (
            '<script>window.__remixContext = {"state":{"loaderData":{"routes/about":'
            '{"founders":[{"name":"Omar Khan","email":"omar@acme.io"}]}}}};</script>'
        )
        r_rx = se.extract_spa_data(remix_doc, "https://acme.io/about", domain="acme.io", company_name="Acme")
        self.assertIn("remix", r_rx["payload_types"])
        self.assertEqual(r_rx["people"][0]["name"], "Omar Khan")
        self.assertEqual(r_rx["people"][0]["title"], "Founder")

        astro_props = {
            "members": [
                1,
                [
                    [
                        0,
                        {
                            "name": [0, "Elena Rossi"],
                            "role": [0, "Director of Supply Chain"],
                            "email": [0, "elena&#64;acme.io"],
                        },
                    ]
                ],
            ]
        }
        astro_doc = f'<astro-island props="{html_lib.escape(json.dumps(astro_props))}"></astro-island>'
        r_as = se.extract_spa_data(astro_doc, "https://acme.io/team", domain="acme.io", company_name="Acme")
        self.assertIn("astro_island", r_as["payload_types"])
        self.assertEqual(r_as["people"][0]["name"], "Elena Rossi")
        self.assertEqual(r_as["people"][0]["email"], "elena@acme.io")
        self.assertEqual(r_as["people"][0]["department"], "Supply Chain")

        gatsby_doc = (
            '<div id="___gatsby"></div><script>window.pageData = '
            '{"result":{"data":{"team":[{"name":"Lukas Weber","role":"Geschäftsführer","email":"mailto\\u003alukas\\u0040acme.de"}]}}};</script>'
        )
        r_ga = se.extract_spa_data(gatsby_doc, "https://acme.de", domain="acme.de", company_name="Acme")
        self.assertIn("gatsby", r_ga["payload_types"])
        self.assertEqual(r_ga["people"][0]["name"], "Lukas Weber")
        self.assertEqual(r_ga["people"][0]["email"], "lukas@acme.de")

        island_doc = (
            '<script type="application/json" id="webflow-props">'
            '{"description":"We have over 100 employees.","people":[{"title":{"rendered":"Vikram Das"},'
            '"role":"VP of Engineering","email":"vikram (at) acme (dot) io"}]}</script>'
            '<script type="application/ld+json">{"@type":"Organization","name":"SkipMe","founder":{"@type":"Person","name":"JsonLd Only"}}</script>'
        )
        r_is = se.extract_spa_data(island_doc, "https://acme.io", domain="acme.io", company_name="Acme")
        self.assertIn("json_island", r_is["payload_types"])
        self.assertEqual(r_is["size_bands"], [(100, 5_000_000)])
        self.assertEqual(r_is["headcount_claims"], [])
        self.assertEqual([p["name"] for p in r_is["people"]], ["Vikram Das"])
        self.assertEqual(r_is["people"][0]["email"], "vikram@acme.io")


class SafetyAndQualityGuardTests(unittest.TestCase):
    def test_cross_person_duplicate_email_and_linkedin_stripped(self):
        payload = {
            "team": [
                {
                    "name": "Alice Smith",
                    "role": "Co-Founder",
                    "email": "shared@acme.io",
                    "linkedin": "https://linkedin.com/in/same-profile",
                },
                {
                    "name": "Bob Jones",
                    "role": "CTO",
                    "email": "shared@acme.io",
                    "linkedin": "https://linkedin.com/in/same-profile",
                },
            ]
        }
        doc = f'<script type="application/json">{json.dumps(payload)}</script>'
        res = se.extract_spa_data(doc, "https://acme.io", domain="acme.io", company_name="Acme")
        self.assertEqual(len(res["people"]), 2)
        for p in res["people"]:
            self.assertIsNone(p["email"])
            self.assertIsNone(p["linkedin_url"])
        self.assertIn("shared@acme.io", res["emails"])

    def test_rejects_foreign_orgs_advisors_former_and_job_listings(self):
        payload = {
            "team": [
                {"name": "Tara Singh", "role": "Director of Product at OtherCorp", "email": "tara@acme.io"},
                {"name": "Samir Patel", "role": "Founder, Starlit Group"},
                {"name": "Wrong Org", "role": "CEO", "company": "ForeignCorp", "website": "https://foreign.org"},
                {"name": "Advisor Person", "role": "CTO", "category": "Advisory Board"},
                {"name": "Former Exec", "role": "CTO", "bio": "Former CTO who now advises funds."},
                {"name": "Real Leader", "role": "Director of Finance", "company": "Acme", "email": "real@acme.io"},
                {"name": "Karan Patel", "role": "Head of Data", "email": "ext@othercorp.com"},
            ],
            "jobs": [
                {"title": "Engineering Manager", "description": "Our company employs 9999 employees."},
            ],
            "portfolio": [
                {"name": "Portfolio Boss", "role": "Founder & CEO", "employeeCount": 5000},
            ],
        }
        doc = f'<script type="application/json">{json.dumps(payload)}</script>'
        res = se.extract_spa_data(doc, "https://acme.io", domain="acme.io", company_name="Acme")
        by_name = {p["name"]: p for p in res["people"]}
        self.assertEqual(set(by_name), {"Real Leader", "Karan Patel"})
        self.assertEqual(by_name["Real Leader"]["email"], "real@acme.io")
        self.assertIsNone(by_name["Karan Patel"]["email"])
        self.assertEqual(res["headcount_claims"], [])
        self.assertEqual(res["size_bands"], [])

    def test_handles_malformed_truncated_huge_and_cyclic_devalue_payloads(self):
        bad_docs = [
            '<script id="__NEXT_DATA__" type="application/json">{broken json</script>',
            '<script id="__NUXT_DATA__" type="application/json">' + json.dumps([["Reactive", 1], {"self": 1}]) + "</script>",
            '<script>self.__next_f.push([1, "' + ("A" * 600_000) + '</script>',
            '<script>window.__NUXT__=' + ("{" * 500) + "</script>",
            "<div>" + ("a" * 100_000) + "</div>",
            "",
        ]
        for doc in bad_docs:
            res = se.extract_spa_data(doc, "https://acme.io", domain="acme.io")
            self.assertEqual(res["people"], [])
            self.assertEqual(res["headcount_claims"], [])


class CmsProbingTests(unittest.TestCase):
    def test_next_data_probe_respects_cap_and_extracts_route_people(self):
        calls: list[str] = []

        def fake_fetch(url: str):
            calls.append(url)
            if url.endswith("/about.json"):
                return {"pageProps": {"employeeCount": 18, "description": "About Acme"}}
            if url.endswith("/team.json"):
                return {
                    "pageProps": {
                        "founders": [
                            {"name": "Maya West", "role": "Co-Founder", "email": "maya@acme.io"},
                            {"name": "Dev Patel", "role": "Co-Founder & CTO", "email": "dev@acme.io"},
                        ]
                    }
                }
            return None

        res = se.probe_spa_cms(
            "https://acme.io",
            domain="acme.io",
            company_name="Acme",
            build_id="build123",
            fetch_json=fake_fetch,
            max_requests=10,  # Must be clamped to 3!
        )
        self.assertEqual(len(calls), 3)
        self.assertEqual(res["requests_made"], 3)
        self.assertEqual(res["headcount_claims"], [18])
        self.assertEqual({p["name"] for p in res["people"]}, {"Maya West", "Dev Patel"})
        self.assertTrue(all(p["provider"] == "spa_next_data_route" for p in res["people"]))
        self.assertTrue(all(p["source_url"] == "https://acme.io/_next/data/build123/team.json" for p in res["people"]))

    def test_wordpress_pages_and_strict_users_filtering(self):
        calls: list[str] = []

        def fake_fetch(url: str):
            calls.append(url)
            if "/wp-json/wp/v2/pages" in url:
                return [
                    {
                        "slug": "privacy-policy",
                        "link": "https://acme.io/privacy-policy/",
                        "title": {"rendered": "Privacy Policy"},
                        "content": {"rendered": "<p>Founder: Wrong Name</p><p>privacy@acme.io</p>"},
                    },
                    {
                        "slug": "about",
                        "link": "https://acme.io/about/",
                        "title": {"rendered": "About Us"},
                        "content": {"rendered": "<p>We are a team of 32 employees.</p>"},
                    },
                    {
                        "slug": "team",
                        "link": "https://acme.io/team/",
                        "title": {"rendered": "Team"},
                        "content": {
                            "rendered": (
                                '<div class="card"><h3>Alice Smith</h3><p>Co-Founder</p></div>'
                                '<div class="card"><h3>Bob Jones</h3><p>Director of Operations</p>'
                                '<a href="mailto:bob@acme.io">Email</a></div>'
                                '<p>We worked with 500 employees at a partner firm.</p>'
                            )
                        },
                    },
                ]
            return None

        res = se.probe_spa_cms(
            "https://acme.io",
            domain="acme.io",
            company_name="Acme",
            cms_hints=["wordpress"],
            fetch_json=fake_fetch,
            max_requests=3,
        )
        # Users endpoint skipped because pages already found real people.
        self.assertEqual(len(calls), 1)
        self.assertEqual(res["headcount_claims"], [32])
        by_name = {p["name"]: p for p in res["people"]}
        self.assertEqual(set(by_name), {"Alice Smith", "Bob Jones"})
        self.assertIsNone(by_name["Alice Smith"]["email"])
        self.assertEqual(by_name["Bob Jones"]["email"], "bob@acme.io")
        self.assertEqual(by_name["Bob Jones"]["source_url"], "https://acme.io/team/")
        self.assertEqual(by_name["Bob Jones"]["provider"], "spa_wp_json_pages")

    def test_wordpress_users_fallback_skips_junk_accounts(self):
        def fake_fetch(url: str):
            if "/wp-json/wp/v2/pages" in url:
                return []
            if "/wp-json/wp/v2/users" in url:
                return [
                    {"name": "admin", "slug": "admin", "description": "CEO"},
                    {"name": "Marketing Team", "slug": "mkt", "description": "VP of Marketing"},
                    {"name": "Jane Doe", "slug": "janedoe", "description": ""},
                    {"name": "Maya Sen", "slug": "maya", "description": "Co-Founder. maya@acme.io"},
                    {"name": "Recruiter Kim", "slug": "kim", "description": "Talent Acquisition Manager. kim@acme.io"},
                    {"name": "Liam Chen", "slug": "liam", "description": "Writes about energy. liam@acme.io"},
                ]
            return None

        res = se.probe_spa_cms(
            "https://acme.io",
            domain="acme.io",
            company_name="Acme",
            cms_hints=["wordpress"],
            fetch_json=fake_fetch,
            max_requests=3,
        )
        self.assertEqual(res["requests_made"], 2)
        self.assertEqual([p["name"] for p in res["people"]], ["Maya Sen"])
        self.assertEqual(res["people"][0]["email"], "maya@acme.io")
        self.assertEqual(res["people"][0]["provider"], "spa_wp_json_users")
        # Company-domain email without a role preserved in emails, no fabricated title.
        self.assertIn("liam@acme.io", res["emails"])
        self.assertNotIn("Liam Chen", {p["name"] for p in res["people"]})
        self.assertNotIn("kim@acme.io", res["emails"])
        self.assertNotIn("kim@acme.io", res["email_sources"])

    def test_ssrf_same_origin_and_403_redirect_guards(self):
        called = False

        def never_call(url: str):
            nonlocal called
            called = True
            return {}

        for bad_url in (
            "http://127.0.0.1/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost:8080/",
            "https://user:pass@acme.io/",
            "file:///etc/passwd",
        ):
            r = se.probe_spa_cms(bad_url, domain="acme.io", build_id="b1", fetch_json=never_call)
            self.assertEqual(r["requests_made"], 0)
            self.assertEqual(r["statuses"]["base"], "blocked")
        self.assertFalse(called)

        # Foreign domain mismatch rejected before probing.
        r_mismatch = se.probe_spa_cms("https://evil.com", domain="acme.io", build_id="b1", fetch_json=never_call)
        self.assertEqual(r_mismatch["requests_made"], 0)
        self.assertEqual(r_mismatch["statuses"]["base"], "blocked")

        # Redirect to another origin is blocked and stops probing immediately.
        session = MagicMock()
        r_redir = MagicMock(status_code=302, headers={"Location": "https://evil.com/data.json"})
        session.get.return_value = r_redir

        r_sess = se.probe_spa_cms(
            "https://acme.io",
            domain="acme.io",
            build_id="b1",
            session=session,
            is_safe_url=lambda u: True,
            max_requests=3,
        )
        self.assertEqual(r_sess["requests_made"], 1)
        self.assertEqual(r_sess["statuses"]["next_data:/_next/data/b1/about.json"], "blocked")

        # 403 stops probing immediately without retrying.
        session_403 = MagicMock()
        session_403.get.return_value = MagicMock(status_code=403, headers={"Content-Type": "application/json"})
        r_403_out = se.probe_spa_cms(
            "https://acme.io",
            domain="acme.io",
            build_id="b1",
            session=session_403,
            is_safe_url=lambda u: True,
            max_requests=3,
        )
        self.assertEqual(r_403_out["requests_made"], 1)
        self.assertEqual(r_403_out["statuses"]["next_data:/_next/data/b1/about.json"], "blocked")

        # Oversized Content-Length rejected cleanly.
        session2 = MagicMock()
        r_big = MagicMock(
            status_code=200,
            headers={"Content-Type": "application/json", "Content-Length": str(se.MAX_RESPONSE_BYTES + 10)},
        )
        session2.get.return_value = r_big
        r_big_out = se.probe_spa_cms(
            "https://acme.io",
            domain="acme.io",
            cms_hints=["wordpress"],
            session=session2,
            is_safe_url=lambda u: True,
            max_requests=1,
        )
        self.assertEqual(r_big_out["statuses"]["wp_pages:/wp-json/wp/v2/pages"], "too_large")
        self.assertEqual(r_big_out["people"], [])

    def test_recruiter_email_quarantined_even_when_repeated_and_nordic_title(self):
        payload = {
            "company": {"description": "Questions? Email nina@acme.io or hello@acme.io."},
            "team": [
                {"name": "Nina Shah", "role": "Talent Acquisition Lead", "email": "nina@acme.io"},
                {"name": "Sofia Lind", "role": "Head of People", "email": "sofia@acme.io"},
                {"name": "Maya West", "role": "Co-Founder", "email": "maya@acme.io"},
            ],
        }
        doc = f'<script type="application/json">{json.dumps(payload)}</script>'
        res = se.extract_spa_data(doc, "https://acme.io/team", domain="acme.io", company_name="Acme")
        self.assertEqual([p["name"] for p in res["people"]], ["Maya West"])
        self.assertEqual({p["name"] for p in res["excluded_people"]}, {"Nina Shah", "Sofia Lind"})
        self.assertNotIn("nina@acme.io", res["emails"])
        self.assertNotIn("sofia@acme.io", res["emails"])
        self.assertNotIn("nina@acme.io", res["email_sources"])
        self.assertIn("maya@acme.io", res["emails"])
        self.assertIn("hello@acme.io", res["emails"])

        # WP users with Nordic recruiter term in bio must not leak into emails.
        def fake_wp(url: str):
            if "/wp-json/wp/v2/pages" in url:
                return []
            return [
                {"name": "Erik Holm", "slug": "erik", "description": "Rekryterare. erik@acme.se"},
                {"name": "Clara Lind", "slug": "clara", "description": "Co-Founder. clara@acme.se"},
            ]

        res_wp = se.probe_spa_cms("https://acme.se", domain="acme.se", cms_hints=["wordpress"], fetch_json=fake_wp)
        self.assertEqual([p["name"] for p in res_wp["people"]], ["Clara Lind"])
        self.assertNotIn("erik@acme.se", res_wp["emails"])
        self.assertIn("erik@acme.se", {p["email"] for p in res_wp["excluded_people"]})

    def test_recruiter_email_quarantined_when_name_fails_validation(self):
        payload = {
            "props": {
                "pageProps": {
                    "team": [
                        {"name": "Elena Vance", "title": "Co-Founder", "email": "elena@modernspaco.io"},
                        {"name": "Nora Talent", "title": "Talent Acquisition Lead", "email": "nora@modernspaco.io"},
                        {"role": "HR Manager", "contact": {"email": "hr.lead@modernspaco.io"}},
                        {"name": "Erik Holm", "role": "Rekryterare", "email": "erik@modernspaco.io"},
                    ]
                }
            }
        }
        doc = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'
        res = se.extract_spa_data(doc, "https://modernspaco.io/team", domain="modernspaco.io", company_name="ModernSpaCo")
        self.assertEqual([p["name"] for p in res["people"]], ["Elena Vance"])
        self.assertEqual(res["emails"], ["elena@modernspaco.io"])
        self.assertNotIn("nora@modernspaco.io", res["emails"])
        self.assertNotIn("nora@modernspaco.io", res["email_sources"])
        self.assertNotIn("hr.lead@modernspaco.io", res["emails"])
        self.assertNotIn("erik@modernspaco.io", res["emails"])
        self.assertEqual([p["name"] for p in res["excluded_people"]], ["Erik Holm"])

        # Same guard on RSC JSX card and WP HTML fragment where name fails _clean_name.
        jsx = [
            "$", "div", None,
            {
                "children": [
                    ["$", "h3", None, {"children": "Nora Talent"}],
                    ["$", "p", None, {"children": "Talent Acquisition Lead"}],
                    ["$", "a", None, {"href": "mailto:nora@modernspaco.io", "children": "Email"}],
                ]
            },
        ]
        rsc_doc = f"<script>self.__next_f.push({json.dumps([1, '1b:' + json.dumps(jsx) + chr(10)])})</script>"
        rsc_res = se.extract_spa_data(rsc_doc, "https://modernspaco.io/team", domain="modernspaco.io", company_name="ModernSpaCo")
        self.assertEqual(rsc_res["people"], [])
        self.assertNotIn("nora@modernspaco.io", rsc_res["emails"])

        def fake_wp_html(url: str):
            return [{
                "slug": "team",
                "link": "https://modernspaco.io/team/",
                "title": {"rendered": "Team"},
                "content": {"rendered": '<div class="card"><h3>Nora Talent</h3><p>Talent Acquisition Lead</p><a href="mailto:nora@modernspaco.io">Email</a></div>'},
            }]

        wp_res = se.probe_spa_cms("https://modernspaco.io", domain="modernspaco.io", cms_hints=["wordpress"], fetch_json=fake_wp_html)
        self.assertEqual(wp_res["people"], [])
        self.assertNotIn("nora@modernspaco.io", wp_res["emails"])

    def test_headcount_ceilings_and_approximations_never_invent_exact_counts(self):
        for text, expected_bands in (
            ("We have fewer than 30 employees.", [(1, 29)]),
            ("Our team has less than 30 employees.", [(1, 29)]),
            ("Under 30 employees building climate tech.", [(1, 29)]),
            ("Below 30 employees globally.", [(1, 29)]),
            ("No more than 25 employees.", [(1, 25)]),
            ("At most 25 employees.", [(1, 25)]),
            ("Up to 25 employees.", [(1, 25)]),
            ("Nearly 30 employees.", []),
            ("Almost 30 employees.", []),
            ("Under 30 years of experience.", []),
            ("Fewer than 30 clients worldwide.", []),
        ):
            counts, bands = se._extract_headcount_text(text)
            self.assertEqual(counts, set(), text)
            self.assertEqual(sorted(bands), expected_bands, text)

    def test_redirect_hop_responses_are_closed(self):
        session = MagicMock()
        r_302 = MagicMock(status_code=302, headers={"Location": "https://acme.io/_next/data/b1/team-v2.json"})
        r_200 = MagicMock(
            status_code=200,
            headers={"Content-Type": "application/json"},
            encoding="utf-8",
        )
        r_200.iter_content.return_value = [b'{"pageProps":{"founders":[{"name":"Maya West"}]}}']
        session.get.side_effect = [r_302, r_200]

        res = se.probe_spa_cms(
            "https://acme.io",
            domain="acme.io",
            build_id="b1",
            session=session,
            is_safe_url=lambda u: True,
            max_requests=1,
        )
        self.assertEqual([p["name"] for p in res["people"]], ["Maya West"])
        r_302.close.assert_called_once()
        r_200.close.assert_called_once()

    def test_nextjs_app_skips_wp_json_probe_unless_wordpress_hinted(self):
        calls: list[str] = []
        se.probe_spa_cms(
            "https://acme.io",
            domain="acme.io",
            cms_hints=["nextjs_app"],
            fetch_json=lambda u: calls.append(u) or None,
        )
        self.assertEqual(calls, [])

        hybrid_calls: list[str] = []
        se.probe_spa_cms(
            "https://acme.io",
            domain="acme.io",
            cms_hints=["nextjs_app", "wordpress"],
            fetch_json=lambda u: hybrid_calls.append(u) or None,
        )
        self.assertTrue(any("/wp-json/wp/v2/pages" in u for u in hybrid_calls))

        unhinted_calls: list[str] = []
        se.probe_spa_cms(
            "https://acme.io",
            domain="acme.io",
            fetch_json=lambda u: unhinted_calls.append(u) or None,
        )
        self.assertTrue(any("/wp-json/wp/v2/pages" in u for u in unhinted_calls))

        for hint in ("sveltekit", "webflow", "framer", "remix", "astro", "gatsby"):
            non_wp_calls: list[str] = []
            se.probe_spa_cms(
                "https://acme.io",
                domain="acme.io",
                cms_hints=[hint],
                fetch_json=lambda u, _c=non_wp_calls: _c.append(u) or None,
            )
            self.assertEqual(non_wp_calls, [], hint)

    def test_multilingual_headcount_and_per_payload_node_cap(self):
        counts, _ = se._extract_headcount_text("Wir haben 48 Mitarbeiter und 48 salariés.")
        self.assertEqual(counts, {48})
        counts_sv, _ = se._extract_headcount_text("Vi är 35 anställda.")
        self.assertEqual(counts_sv, {35})

        big_island = {"items": [{"x": i} for i in range(6000)]}
        next_payload = {"props": {"pageProps": {"founders": [{"name": "Maya West", "role": "Co-Founder"}]}}}
        doc = (
            f'<script type="application/json">{json.dumps(big_island)}</script>'
            f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_payload)}</script>'
        )
        res = se.extract_spa_data(doc, "https://acme.io", domain="acme.io", company_name="Acme")
        self.assertEqual([p["name"] for p in res["people"]], ["Maya West"])


if __name__ == "__main__":
    unittest.main()
