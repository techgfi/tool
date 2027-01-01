"""Offline unit tests for web_discovery.py (no network, no DB, no paid APIs)."""

import base64
import io
import json
import unittest
from contextlib import redirect_stdout
from urllib.parse import quote

import web_discovery as wd


def _resp(status_code=200, body="", headers=None, url="https://example.test/"):
    return {
        "status_code": status_code,
        "headers": headers or {},
        "text": body,
        "url": url,
    }


def _ddg_html(items):
    blocks = []
    for title, href, snippet in items:
        blocks.append(
            f'<div class="result results_links">'
            f'<a class="result__a" href="{href}">{title}</a>'
            f'<a class="result__snippet">{snippet}</a>'
            f'</div>'
        )
    return "<html><body>" + "".join(blocks) + "</body></html>"


def _ddg_lite(items):
    rows = []
    for title, href, snippet in items:
        rows.append(
            f'<tr><td><a class="result-link" href="{href}">{title}</a></td></tr>'
            f'<tr><td class="result-snippet">{snippet}</td></tr>'
        )
    return "<html><body><table>" + "".join(rows) + "</table></body></html>"


class EmailAndHomonymTests(unittest.TestCase):
    def test_company_domain_only_email_filtering(self):
        domain = "northgrid.io"
        for bad in (
            "maya@gmail.com",
            "maya@yahoo.com",
            "maya@outlook.com",
            "123+maya@users.noreply.github.com",
            "noreply@northgrid.io",
            "no-reply@northgrid.io",
            "hello@northgrid.io",
            "info@northgrid.io",
            "contact@northgrid.io",
            "team@northgrid.io",
            "careers@northgrid.io",
            "hr@northgrid.io",
            "oss@northgrid.io",
            "opensource@northgrid.io",
            "dev@northgrid.io",
            "github@northgrid.io",
            "privacy@northgrid.io",
            "press@northgrid.io",
            "maya@othercompany.io",
            "maya@northgrid.com",  # different TLD
            "not-an-email",
        ):
            self.assertIsNone(wd._clean_strict_email(bad, domain), f"should reject {bad}")

        self.assertIsNone(wd._clean_strict_email("maya@northgrid.io", ""))
        self.assertEqual(wd._clean_strict_email("Maya@Northgrid.IO", domain), "maya@northgrid.io")
        self.assertEqual(wd._clean_strict_email("maya.west@northgrid.io", domain), "maya.west@northgrid.io")
        self.assertEqual(wd._clean_strict_email("maya@eng.northgrid.io", domain), "maya@eng.northgrid.io")

    def test_github_org_verification_and_homonym_rejection(self):
        ok, reason = wd.verify_github_org(
            {"login": "northgrid", "name": "Northgrid", "blog": "www.northgrid.io/about", "is_verified": True},
            "Northgrid", "northgrid.io",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "verified_org_domain_match")

        ok, reason = wd.verify_github_org(
            {"login": "ng-labs", "name": "Northgrid", "blog": "https://docs.northgrid.io"},
            "Northgrid Inc.", "northgrid.io",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "blog_domain_match")

        ok, reason = wd.verify_github_org(
            {"login": "northgrid", "name": "Northgrid", "email": "hello@northgrid.io"},
            "Northgrid", "northgrid.io",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "email_domain_and_name_match")

        # Homonyms must be rejected.
        for bad_org, expected in (
            ({"login": "northgrid", "name": "Northgrid", "blog": "https://northgrid-logistics.com"}, "blog_domain_mismatch"),
            ({"login": "northgrid", "name": "Northgrid", "blog": "https://northgrid.com"}, "blog_domain_mismatch"),
            ({"login": "northgrid", "name": "Northgrid", "blog": ""}, "unverified_homonym_risk"),
            ({"login": "northgrid", "name": "Northgrid", "blog": "https://twitter.com/northgrid"}, "unverified_homonym_risk"),
        ):
            ok, reason = wd.verify_github_org(bad_org, "Northgrid", "northgrid.io")
            self.assertFalse(ok, f"should reject {bad_org}")
            self.assertEqual(reason, expected)

    def test_search_result_homonym_rejection(self):
        # Different domain for homonym company.
        self.assertFalse(wd.result_matches_company(
            {"url": "https://apexlogistics.com/team", "title": "Apex CEO Tom Brown",
             "snippet": "Apex Logistics expands its fleet at apexlogistics.com."},
            "Apex", "apexclimate.io",
        ))
        # Short single-word company with no domain mention on trusted host.
        self.assertFalse(wd.result_matches_company(
            {"url": "https://crunchbase.com/organization/apex", "title": "Apex - Founded by Tom Brown",
             "snippet": "Apex builds consumer apps."},
            "Apex", "apexclimate.io",
        ))
        # Exact domain mention passes even on third-party site.
        self.assertTrue(wd.result_matches_company(
            {"url": "https://news.example.org/story", "title": "Northgrid raises seed round",
             "snippet": "Northgrid (northgrid.io) was founded by Maya West and Alex Park."},
            "Northgrid", "northgrid.io",
        ))
        # Trusted host with distinctive multi-word name and no conflicting domain passes.
        self.assertTrue(wd.result_matches_company(
            {"url": "https://www.ycombinator.com/companies/northgrid-energy",
             "title": "Northgrid Energy | Y Combinator",
             "snippet": "Founders: Maya West (CEO), Alex Park (CTO)."},
            "Northgrid Energy", "northgrid.io",
        ))


class GitHubDiscoveryTests(unittest.TestCase):
    def test_github_discovery_org_members_and_readme_with_filters(self):
        calls = []
        readme_md = (
            "# Northgrid Engine\n"
            "Maintained by Maya West, Co-Founder & CTO (maya.west@northgrid.io).\n"
            "For security or oss questions email oss@northgrid.io or noreply@northgrid.io.\n"
            "Recruiter contact: Sarah Lee, Talent Acquisition Manager — sarah.lee@northgrid.io.\n"
            "We also support g-recaptcha integrations in our demo app.\n"
        )
        encoded_readme = base64.b64encode(readme_md.encode("utf-8")).decode("ascii")

        def fetch(url, headers=None, params=None, timeout=None):
            calls.append((url, dict(headers or {})))
            if url == "https://api.github.com/orgs/northgrid":
                return _resp(200, json.dumps({
                    "login": "northgrid",
                    "name": "Northgrid",
                    "blog": "https://northgrid.io",
                    "email": "opensource@northgrid.io",  # generic OSS -> must ignore!
                    "is_verified": True,
                    "html_url": "https://github.com/northgrid",
                    "description": "Grid software founded by Alex Park and Maya West",
                }), headers={"content-type": "application/json"}, url=url)
            if "/public_members" in url:
                return _resp(200, json.dumps([
                    {"login": "alexp", "type": "User"},
                    {"login": "sarahr", "type": "User"},
                    {"login": "otherco", "type": "User"},
                ]), url=url)
            if "/repos?" in url:
                return _resp(200, json.dumps([
                    {"name": "forked-lib", "fork": True, "archived": False, "stargazers_count": 999,
                     "html_url": "https://github.com/northgrid/forked-lib"},
                    {"name": "old-repo", "fork": False, "archived": True, "stargazers_count": 500,
                     "html_url": "https://github.com/northgrid/old-repo"},
                    {"name": "engine", "fork": False, "archived": False, "stargazers_count": 42,
                     "pushed_at": "2026-12-01T00:00:00Z",
                     "html_url": "https://github.com/northgrid/engine"},
                ]), url=url)
            if url.endswith("/repos/northgrid/engine/readme"):
                return _resp(200, json.dumps({"encoding": "base64", "content": encoded_readme}),
                             headers={"content-type": "application/json"}, url=url)
            if url.endswith("/users/alexp"):
                return _resp(200, json.dumps({
                    "login": "alexp", "type": "User", "name": "Alex Park",
                    "company": "@northgrid", "email": "alex@northgrid.io",
                    "bio": "Co-Founder & CEO building climate tech",
                    "html_url": "https://github.com/alexp",
                }), url=url)
            if url.endswith("/users/sarahr"):
                return _resp(200, json.dumps({
                    "login": "sarahr", "type": "User", "name": "Sarah Lee",
                    "company": "Northgrid", "email": "sarah.lee@northgrid.io",
                    "bio": "Technical Recruiter at Northgrid",
                    "html_url": "https://github.com/sarahr",
                }), url=url)
            if url.endswith("/users/otherco"):
                return _resp(200, json.dumps({
                    "login": "otherco", "type": "User", "name": "Dan Kim",
                    "company": "Unrelated Corp", "email": "dan@unrelated.com",
                    "bio": "CTO at Unrelated Corp",
                    "html_url": "https://github.com/otherco",
                }), url=url)
            return _resp(404, "", url=url)

        cache = {}
        res = wd.discover_github(
            "northgrid.io", "Northgrid",
            fetch_fn=fetch,
            is_safe_url=lambda _u: True,
            env={"GITHUB_TOKEN": "ghp_test_secret_token"},
            max_requests=8,
            cache=cache,
        )
        self.assertEqual(res["status"], "ok")
        self.assertLessEqual(res["requests_made"], 8)
        self.assertTrue(all("Authorization" in h and h["Authorization"] == "Bearer ghp_test_secret_token" for _, h in calls))
        # Forked and archived repos skipped.
        self.assertFalse(any("forked-lib" in u or "old-repo" in u for u, _ in calls))
        names = {p["name"] for p in res["people"]}
        self.assertIn("Maya West", names)
        self.assertIn("Alex Park", names)
        self.assertNotIn("Sarah Lee", names)
        self.assertNotIn("Dan Kim", names)
        # Emails strictly non-generic company-domain, no recruiter email, all unverified.
        self.assertEqual(set(res["emails"]), {"alex@northgrid.io", "maya.west@northgrid.io"})
        self.assertNotIn("opensource@northgrid.io", res["emails"])
        self.assertNotIn("sarah.lee@northgrid.io", res["emails"])
        self.assertTrue(all(p["email_status"] in {"unverified", "unknown"} for p in res["people"]))
        self.assertTrue(any(p["name"] == "Sarah Lee" for p in res["excluded_people"]))

        # Cache hit on repeat call makes zero new HTTP requests.
        prev_calls = len(calls)
        res2 = wd.discover_github(
            "northgrid.io", "Northgrid",
            fetch_fn=fetch, is_safe_url=lambda _u: True, env={}, max_requests=8, cache=cache,
        )
        self.assertEqual(len(calls), prev_calls)
        self.assertEqual(res2["requests_made"], 0)
        self.assertEqual(res2["status"], "ok")

    def test_github_homonym_search_and_contributors_fallback(self):
        def fetch(url, headers=None, params=None, timeout=None):
            if url == "https://api.github.com/orgs/northgrid":
                return _resp(200, json.dumps({
                    "login": "northgrid", "name": "Northgrid", "blog": "https://northgrid-evil.com"
                }), url=url)
            if "search/users" in url:
                return _resp(200, json.dumps({"items": [{"login": "northgrid"}, {"login": "northgrid-energy"}]}), url=url)
            if url == "https://api.github.com/orgs/northgrid-energy":
                return _resp(200, json.dumps({
                    "login": "northgrid-energy", "name": "Northgrid Energy", "blog": "https://northgrid.io",
                    "html_url": "https://github.com/northgrid-energy",
                }), url=url)
            if "/public_members" in url:
                return _resp(200, json.dumps([]), url=url)
            if "/repos?" in url:
                return _resp(200, json.dumps([
                    {"name": "core", "fork": False, "archived": False, "stargazers_count": 5,
                     "html_url": "https://github.com/northgrid-energy/core"}
                ]), url=url)
            if url.endswith("/readme"):
                return _resp(404, "", url=url)
            if url.endswith("/contributors?per_page=5"):
                return _resp(200, json.dumps([
                    {"login": "dependabot[bot]", "type": "Bot"},
                    {"login": "priyan", "type": "User"},
                ]), url=url)
            if url.endswith("/users/priyan"):
                return _resp(200, json.dumps({
                    "login": "priyan", "type": "User", "name": "Priya Nair",
                    "email": "priya@northgrid.io", "bio": "Engineering Manager",
                    "html_url": "https://github.com/priyan",
                }), url=url)
            return _resp(404, "", url=url)

        res = wd.discover_github(
            "northgrid.io", "Northgrid Energy",
            fetch_fn=fetch, is_safe_url=lambda _u: True, env={}, max_requests=10,
        )
        self.assertEqual(res["github_org"]["login"], "northgrid-energy")
        self.assertEqual(res["emails"], ["priya@northgrid.io"])
        self.assertEqual(res["people"][0]["name"], "Priya Nair")

    def test_github_rate_limit_stops_immediately_and_trips_breaker(self):
        calls = []

        def fetch(url, headers=None, params=None, timeout=None):
            calls.append(url)
            return _resp(403, "API rate limit exceeded", headers={"X-RateLimit-Remaining": "0"}, url=url)

        state = {}
        res = wd.discover_github(
            "northgrid.io", "Northgrid", fetch_fn=fetch, is_safe_url=lambda _u: True, env={}, state=state,
        )
        self.assertEqual(res["status"], "rate_limited")
        self.assertEqual(len(calls), 1)
        self.assertIn("github", state["blocked_providers"])

        # Subsequent domain skipped with zero calls.
        res2 = wd.discover_github(
            "other.io", "Other", fetch_fn=fetch, is_safe_url=lambda _u: True, env={}, state=state,
        )
        self.assertEqual(res2["status"], "rate_limited")
        self.assertEqual(len(calls), 1)


class QueryAndSearchTests(unittest.TestCase):
    def test_founder_vs_dept_manager_query_building(self):
        fq = wd.build_search_queries(
            'Northgrid "Energy"\n', "www.northgrid.io", target_role="founder", max_queries=3
        )
        self.assertEqual(len(fq), 3)
        self.assertIn('"founder" OR "co-founder" OR "CEO"', fq[0])
        self.assertIn('"northgrid.io"', fq[0])
        self.assertIn("site:ycombinator.com", fq[1])
        self.assertIn('"@northgrid.io"', fq[2])
        self.assertFalse(any("\n" in q for q in fq))

        mq = wd.build_search_queries(
            "Assystem", "assystem.com", target_role="hiring_manager_or_ta",
            departments=["HR", "Electrical Engineering & Technical Solutions"], max_queries=3,
        )
        self.assertEqual(len(mq), 3)
        self.assertIn("Electrical Engineering", mq[0])
        self.assertNotIn('"HR"', mq[0])
        self.assertIn("site:assystem.com", mq[1])
        self.assertIn("newsroom", mq[1])
        self.assertIn('"@assystem.com"', mq[2])

    def test_ddg_html_and_lite_parsers_unwrap_redirects(self):
        target = "https://www.ycombinator.com/companies/northgrid"
        ddg_href = f"//duckduckgo.com/l/?uddg={quote(target, safe='')}&rut=abc"
        html = _ddg_html([
            ("Northgrid | Y Combinator", ddg_href, "Founders: Maya West (CEO), Alex Park (CTO)."),
            ("Local", "http://127.0.0.1/admin", "should be dropped"),
        ])
        parsed = wd.parse_ddg_results(html)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["url"], target)

        lite_html = _ddg_lite([
            ("Assystem team", ddg_href, "Claire Martin, Director of Electrical Engineering at Assystem"),
        ])
        parsed_lite = wd.parse_ddg_results(lite_html)
        self.assertEqual(len(parsed_lite), 1)
        self.assertIn("Claire Martin", parsed_lite[0]["snippet"])

    def test_web_search_multi_founder_recruiter_and_cross_person_safety(self):
        yc_url = "https://www.ycombinator.com/companies/northgrid-energy"
        li_url = "https://www.linkedin.com/in/maya-west-12345"
        html = _ddg_html([
            ("Northgrid Energy | Y Combinator", f"//duckduckgo.com/l/?uddg={quote(yc_url, safe='')}",
             "Northgrid Energy (northgrid.io) — Founders: Maya West (CEO), Alex Park (CTO). "
             "Contact: Maya West, Co-Founder & CEO maya.west@northgrid.io | "
             "Alex Park, Co-Founder & CTO alex.park@northgrid.io | "
             "Sarah Lee, Talent Acquisition Manager sarah.lee@northgrid.io | "
             "Former CTO of Northgrid, Tim Old, joined OtherCo."),
            ("Maya West - Head of Customer Success - Northgrid Energy", li_url,
             "Maya West is Head of Customer Success at Northgrid Energy (northgrid.io)."),
            ("Apex Logistics CEO", "https://apexlogistics.com/news",
             "Tom Brown is CEO of Apex Logistics at apexlogistics.com."),
            ("Northgrid Energy press release", "https://www.prnewswire.com/news/northgrid",
             "Northgrid Energy (northgrid.io) appoints Priya Nair as VP Nuclear Engineering. "
             "Media contact: Press Office press@pragency.com. "
             "Co-Founder & CEO Jane Doe (jane@northgrid.io), Co-Founder & CTO John Smith (john@northgrid.io)."),
        ])
        sleeps = []
        calls = []

        def fetch(url, headers=None, params=None, timeout=None):
            calls.append((url, params))
            return _resp(200, html, headers={"content-type": "text/html"}, url=url)

        res = wd.discover_web_search(
            "northgrid.io", "Northgrid Energy", target_role="founder",
            fetch_fn=fetch, is_safe_url=lambda _u: True, env={},
            max_queries=2, min_delay_sec=1.5, sleep_fn=sleeps.append,
        )
        self.assertEqual(res["provider"], "ddg")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(sleeps, [1.5])
        self.assertTrue(all("brave" not in u for u, _ in calls))

        by_name = {}
        for p in res["people"]:
            by_name.setdefault(p["name"], []).append(p)
        self.assertIn("Maya West", by_name)
        self.assertIn("Alex Park", by_name)
        self.assertIn("Priya Nair", by_name)
        self.assertIn("Jane Doe", by_name)
        self.assertIn("John Smith", by_name)
        # Excluded: recruiter, former, homonym, PR agency.
        self.assertNotIn("Sarah Lee", by_name)
        self.assertNotIn("Tim Old", by_name)
        self.assertNotIn("Tom Brown", by_name)
        self.assertTrue(any(p["name"] == "Sarah Lee" for p in res["excluded_people"]))
        self.assertNotIn("sarah.lee@northgrid.io", res["emails"])
        self.assertNotIn("press@pragency.com", res["emails"])

        # Cross-person safety: non-dot emails in a 2-person segment must NOT be guessed.
        jane = by_name["Jane Doe"][0]
        john = by_name["John Smith"][0]
        self.assertIsNone(jane["email"])
        self.assertIsNone(john["email"])
        # Dot-emails and isolated segments attach accurately and stay unverified.
        self.assertEqual(by_name["Maya West"][0]["email"], "maya.west@northgrid.io")
        self.assertEqual(by_name["Alex Park"][0]["email"], "alex.park@northgrid.io")
        self.assertEqual(by_name["Maya West"][0]["email_status"], "unverified")
        self.assertTrue(any(p["linkedin_url"] == li_url for p in by_name["Maya West"]))
        self.assertTrue(all(p["linkedin_url"] is None for p in by_name["Alex Park"]))
        # Department title preserved and company suffix cleaned.
        self.assertTrue(any(p["title"] == "Head of Customer Success" for p in by_name["Maya West"]))
        # Verify same-source duplicate collapsed cleanly for Alex Park.
        self.assertEqual(len(by_name["Alex Park"]), 1)
        # role_kind uses contract #10's "dept_lead" (never legacy "dept_head").
        self.assertTrue(all(p["role_kind"] != "dept_head" for p in res["people"]))
        self.assertTrue(any(p["role_kind"] == "dept_lead" for p in by_name["Priya Nair"]))

    def _search_apis(self, fetch, **kwargs):
        return wd.discover_web_search(
            "assystem.com", "Assystem", target_role="hiring_manager",
            departments=["Electrical Engineering"], fetch_fn=fetch,
            is_safe_url=lambda _u: True, sleep_fn=None,
            env={"TINYFISH_API_KEY": "tiny", "TAVILY_API_KEY": "tav"}, **kwargs,
        )

    def test_tinysearch_and_tavily_share_query_cap_and_filter_results(self):
        calls = []

        def fetch(url, **kwargs):
            calls.append((url, kwargs))
            if len(calls) <= 2:
                return _resp(200, '{"results":[]}')
            return _resp(200, json.dumps({"results": [
                {"url": "https://assystem.com/team", "title": "Assystem",
                 "content": "Claire Martin, Director of Electrical Engineering. claire.martin@assystem.com"},
                {"url": "http://127.0.0.1/", "content": "wrong@assystem.com"},
            ]}))

        res = self._search_apis(fetch)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][1]["headers"]["X-API-Key"], "tiny")
        self.assertEqual(calls[0][1]["params"]["query"], res["queries_run"][0])
        self.assertEqual(calls[2][1]["headers"]["Authorization"], "Bearer tav")
        self.assertEqual(calls[2][1]["json"]["search_depth"], "basic")
        self.assertEqual(res["emails"], ["claire.martin@assystem.com"])
        self.assertEqual(res["people"][0]["email_status"], "unverified")
        self.assertEqual(res["api_statuses"], {"tinysearch": "no_results", "tavily": "ok"})

    def test_tinysearch_cache_and_run_budget(self):
        calls = []

        def fetch(url, **kwargs):
            calls.append(url)
            return _resp(200, json.dumps({"results": [{"url": "https://assystem.com/team",
                "title": "Assystem", "snippet": "Contact claire.martin@assystem.com"}]}))

        cache, state = {}, {}
        for _ in range(2):
            res = self._search_apis(fetch, max_queries=1, cache=cache, state=state)
            self.assertEqual(res["emails"], ["claire.martin@assystem.com"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(state["search_budget"].remaining["tinysearch"], 149)
        state["search_budget"].remaining["tinysearch"] = 0
        res = self._search_apis(fetch, max_queries=1, state=state)
        self.assertEqual(res["provider"], "tavily")
        self.assertEqual(res["api_statuses"]["tinysearch"], "budget_exhausted")

    def test_api_breaker_shared_by_worker_snapshots(self):
        for code in (302, 401, 429):
            calls = []
            budget = wd.SearchBudget()

            def fetch(url, **kwargs):
                calls.append(url)
                if "tinyfish" in url:
                    return _resp(code, "", {"Location": "https://elsewhere.example/"})
                return _resp(200, '{"results":[]}')

            for _ in range(2):
                self._search_apis(fetch, max_queries=2, state={"search_budget": budget})
            self.assertEqual(calls, ["https://api.search.tinyfish.ai/"] + ["https://api.tavily.com/search"] * 4)

    def test_search_api_failures_return_none_and_fall_back_without_advancing_queries_run(self):
        for code in (429, 401, 500):
            calls = []
            budget = wd.SearchBudget()

            def fetch_fallback(url, _code=code, **kwargs):
                calls.append(url)
                if "tinyfish" in url:
                    return _resp(_code, "error")
                return _resp(200, json.dumps({"results": [
                    {"url": "https://assystem.com/team", "title": "Assystem",
                     "content": "Claire Martin, Director of Electrical Engineering. claire.martin@assystem.com"}
                ]}))

            res = self._search_apis(fetch_fallback, max_queries=1, state={"search_budget": budget})
            self.assertEqual(calls, ["https://api.search.tinyfish.ai/", "https://api.tavily.com/search"])
            self.assertEqual(res["emails"], ["claire.martin@assystem.com"])
            self.assertEqual(res["api_statuses"]["tavily"], "ok")
            self.assertEqual(len(res["queries_run"]), 1)

            # When every provider (API + legacy DDG) fails, queries_run must stay empty.
            def fetch_all_fail(url, _code=code, **kwargs):
                return _resp(_code, "error")

            all_failed = self._search_apis(fetch_all_fail, max_queries=1, state={"search_budget": wd.SearchBudget()})
            self.assertEqual(all_failed["queries_run"], [])
            status, parsed = wd.SearchBudget().search(
                "tinysearch", "tiny", "test", deadline=None, sleep_fn=None,
                fetch_fn=fetch_all_fail, is_safe_url=lambda _u: True,
            )
            self.assertNotEqual(status, "ok")
            self.assertIsNone(parsed)

    def test_brave_used_only_when_key_present(self):
        calls = []
        payload = json.dumps({
            "web": {
                "results": [{
                    "title": "Assystem appoints Claire Martin",
                    "url": "https://www.assystem.com/en/newsroom/claire-martin",
                    "description": "Assystem appointed Claire Martin as Director of Electrical Engineering.",
                    "extra_snippets": ["Contact Claire Martin at claire.martin@assystem.com"],
                }]
            }
        })

        def fetch(url, headers=None, params=None, timeout=None):
            calls.append((url, headers, params))
            return _resp(200, payload, headers={"content-type": "application/json"}, url=url)

        res = wd.discover_web_search(
            "assystem.com", "Assystem", target_role="hiring_manager",
            departments=["Electrical Engineering"], fetch_fn=fetch,
            is_safe_url=lambda _u: True, env={"BRAVE_SEARCH_API_KEY": "bsk_test"},
            max_queries=1,
        )
        self.assertEqual(res["provider"], "brave")
        self.assertEqual(calls[0][0], wd.BRAVE_SEARCH_URL)
        self.assertEqual(calls[0][1]["X-Subscription-Token"], "bsk_test")
        self.assertEqual(res["people"][0]["name"], "Claire Martin")
        self.assertEqual(res["people"][0]["title"], "Director of Electrical Engineering")
        self.assertEqual(res["people"][0]["email"], "claire.martin@assystem.com")
        self.assertEqual(res["people"][0]["email_status"], "unverified")
        self.assertEqual(res["people"][0]["department"], "Electrical Engineering")

    def test_captcha_403_429_graceful_skip_no_retry(self):
        for label, response, expected in (
            ("403", _resp(403, "Forbidden"), "blocked"),
            ("429", _resp(429, "Too many requests"), "rate_limited"),
            ("captcha", _resp(200, '<div class="anomaly-modal">bots use DuckDuckGo</div>',
                              headers={"content-type": "text/html"}), "captcha"),
        ):
            calls = []

            def fetch(url, headers=None, params=None, timeout=None, _r=response):
                calls.append(url)
                return _r

            state = {}
            res = wd.discover_web_search(
                "northgrid.io", "Northgrid", target_role="founder",
                fetch_fn=fetch, is_safe_url=lambda _u: True, env={},
                max_queries=3, state=state, sleep_fn=lambda _s: None,
            )
            self.assertEqual(res["status"], expected, f"case {label}")
            self.assertEqual(len(calls), 1, f"must not retry or bypass on {label}")
            self.assertIn("ddg", state["blocked_providers"])


class PressReleaseSitemapAndContractTests(unittest.TestCase):
    def test_press_release_extractor_and_pr_boilerplate_exclusion(self):
        html = """
        <html><body>
          <article>
            <h1>Assystem expands nuclear team</h1>
            <p>Assystem (assystem.com) appointed Claire Martin as VP Nuclear Engineering.</p>
            <p>Reach out to Claire Martin (<a href="mailto:claire.martin@assystem.com">email</a>).</p>
            <p>Media contact: Jane PR, press@pragency.com</p>
            <p>For more information, contact corporate@assystem.com</p>
          </article>
        </body></html>
        """
        out = wd.extract_press_release_contacts(
            html, "https://www.assystem.com/newsroom/nuclear-2026",
            company_name="Assystem", domain="assystem.com",
        )
        self.assertEqual(out["emails"], ["claire.martin@assystem.com"])
        self.assertEqual(out["people"][0]["name"], "Claire Martin")
        self.assertEqual(out["people"][0]["email_status"], "unverified")
        self.assertEqual(out["people"][0]["provider"], "web_press_release")

        # Unrelated homonym press release ignored.
        bad = wd.extract_press_release_contacts(
            "<html><body><p>Apex Logistics appointed Tom Brown as CEO at apexlogistics.com.</p></body></html>",
            "https://www.prnewswire.com/apex-logistics",
            company_name="Apex", domain="apexclimate.io",
        )
        self.assertEqual(bad["people"], [])
        self.assertEqual(bad["emails"], [])

    def test_sitemap_contact_urls_ranking_and_domain_guard(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <urlset>
          <url><loc>https://assystem.com/blog/random-post</loc></url>
          <url><loc>https://external.org/newsroom/claire-martin</loc></url>
          <url><loc>https://assystem.com/newsroom/brochure.pdf</loc></url>
          <url><loc>https://assystem.com/electrical-engineering/overview</loc></url>
          <url><loc>https://assystem.com/newsroom/press-releases</loc></url>
          <url><loc>https://assystem.com/people/claire-martin</loc></url>
        </urlset>"""
        urls = wd.extract_sitemap_contact_urls(
            xml, "assystem.com", departments=["Electrical Engineering"], manager_names=["Claire Martin"],
        )
        self.assertEqual(urls, [
            "https://assystem.com/people/claire-martin",
            "https://assystem.com/newsroom/press-releases",
            "https://assystem.com/electrical-engineering/overview",
        ])

    def test_ssrf_and_redirect_guards(self):
        for bad in (
            "http://127.0.0.1/secret",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::ffff:127.0.0.1]/",
            "file:///etc/passwd",
            "https://user:pass@northgrid.io/",
            "https://northgrid.io:8080/",
        ):
            self.assertFalse(wd.is_safe_public_url(bad, resolve_dns=False), f"unsafe url allowed: {bad}")

        seen = []

        def fetch_redirect(url, headers=None, params=None, timeout=None):
            seen.append(url)
            if url == "https://northgrid.io/start":
                return _resp(302, "", headers={"Location": "http://127.0.0.1/secret"}, url=url)
            raise AssertionError(f"should not follow unsafe redirect to {url}")

        st, _code, _hdrs, _body, _final = wd._http_request(
            "https://northgrid.io/start",
            fetch_fn=fetch_redirect,
            is_safe_url=lambda u: "127.0.0.1" not in u,
        )
        self.assertEqual(st, "unsafe_url")
        self.assertEqual(seen, ["https://northgrid.io/start"])

    def test_cross_origin_and_downgrade_redirect_strip_auth_headers(self):
        seen_headers = []

        def fetch(url, headers=None, params=None, timeout=None):
            seen_headers.append((url, dict(headers or {})))
            if url == "https://api.github.com/orgs/northgrid":
                return _resp(302, "", headers={"Location": "https://evil.example/steal"}, url=url)
            if url == "https://evil.example/steal":
                return _resp(302, "", headers={"Location": "http://evil.example/plain"}, url=url)
            return _resp(200, "{}", headers={"content-type": "application/json"}, url=url)

        st, _c, _h, _b, _f = wd._http_request(
            "https://api.github.com/orgs/northgrid",
            fetch_fn=fetch,
            is_safe_url=lambda _u: True,
            headers={
                "Authorization": "Bearer SECRET_GH",
                "X-Subscription-Token": "SECRET_BRAVE",
                "Cookie": "session=SECRET_COOKIE",
            },
            check_captcha_body=False,
        )
        self.assertEqual(st, "ok")
        self.assertEqual(len(seen_headers), 3)
        self.assertEqual(seen_headers[0][1]["Authorization"], "Bearer SECRET_GH")
        for _url, hdrs in seen_headers[1:]:
            lower = {k.lower() for k in hdrs}
            self.assertNotIn("authorization", lower)
            self.assertNotIn("x-subscription-token", lower)
            self.assertNotIn("cookie", lower)

    def test_verifier_regressions_email_linkedin_contributors_bio_nordic_and_url_query(self):
        # 1. Cross-person email leak in single-person segment rejected.
        people, _ex, _em = wd._extract_people_from_text_block(
            "Jane Doe, CEO announced the launch, email bob.smith@acme.com for partnerships.",
            company_name="Acme", domain="acme.com", provider="web_search", source_url="https://acme.com/news",
        )
        self.assertEqual(people[0]["name"], "Jane Doe")
        self.assertIsNone(people[0]["email"])

        # 2. LinkedIn /in/ slug mismatch rejected even when only 1 person extracted.
        people_li, _ex_li, _em_li = wd._extract_people_from_text_block(
            "Jane Doe, CEO at Acme (acme.com).",
            company_name="Acme", domain="acme.com", provider="web_search",
            source_url="https://www.linkedin.com/in/bob-jones-999",
            page_linkedin_url="https://www.linkedin.com/in/bob-jones-999",
        )
        self.assertEqual(people_li[0]["name"], "Jane Doe")
        self.assertIsNone(people_li[0]["linkedin_url"])

        # 3. GitHub /contributors fallback rejects blank-company unrelated contributor,
        #    and bio "@OtherCorp" / "| OtherCorp" foreign orgs are rejected while "@northgrid" passes.
        self.assertTrue(wd._foreign_org_in_clause("CTO @OtherCorp", "Northgrid", "northgrid.io", org_login="northgrid"))
        self.assertTrue(wd._foreign_org_in_clause("VP Engineering | OtherCorp", "Northgrid", "northgrid.io", org_login="northgrid"))
        self.assertFalse(wd._foreign_org_in_clause("CTO @northgrid", "Northgrid", "northgrid.io", org_login="northgrid"))

        def fetch_contrib(url, headers=None, params=None, timeout=None):
            if url == "https://api.github.com/orgs/northgrid":
                return _resp(200, json.dumps({
                    "login": "northgrid", "name": "Northgrid", "blog": "https://northgrid.io",
                    "html_url": "https://github.com/northgrid",
                }), url=url)
            if "/public_members" in url:
                return _resp(200, json.dumps([]), url=url)
            if "/repos?" in url:
                return _resp(200, json.dumps([{
                    "name": "lib", "fork": False, "archived": False, "stargazers_count": 10,
                    "html_url": "https://github.com/northgrid/lib",
                }]), url=url)
            if url.endswith("/readme"):
                return _resp(404, "", url=url)
            if "/contributors?" in url:
                return _resp(200, json.dumps([
                    {"login": "stranger", "type": "User"},
                    {"login": "otherbio", "type": "User"},
                ]), url=url)
            if url.endswith("/users/stranger"):
                return _resp(200, json.dumps({
                    "login": "stranger", "type": "User", "name": "Eve Stranger",
                    "company": "", "email": "", "bio": "Founder & CEO",
                    "html_url": "https://github.com/stranger",
                }), url=url)
            if url.endswith("/users/otherbio"):
                return _resp(200, json.dumps({
                    "login": "otherbio", "type": "User", "name": "Sam Other",
                    "company": "Northgrid", "email": "", "bio": "CTO @OtherCorp",
                    "html_url": "https://github.com/otherbio",
                }), url=url)
            return _resp(404, "", url=url)

        gh = wd.discover_github(
            "northgrid.io", "Northgrid", fetch_fn=fetch_contrib, is_safe_url=lambda _u: True,
            env={}, max_requests=10,
        )
        self.assertEqual(gh["people"], [])

        # 4. Nordic recruiter excluded and role title parens preserved cleanly.
        p_nord, ex_nord, em_nord = wd._extract_people_from_text_block(
            "Sofia Lind, Rekryterare, sofia.lind@acme.se",
            company_name="Acme", domain="acme.se", provider="web_search", source_url="https://acme.se/team",
        )
        self.assertEqual(p_nord, [])
        self.assertEqual(em_nord, [])
        self.assertEqual(ex_nord[0]["name"], "Sofia Lind")
        self.assertEqual(ex_nord[0]["email"], "sofia.lind@acme.se")
        self.assertEqual(wd._clean_role_title("Company contact (web)"), "Company contact (web)")

        # 5. Domain in query string must not satisfy result_matches_company or mask conflicting domain.
        self.assertFalse(wd.result_matches_company(
            {"url": "https://evil.com/?ref=acme.com", "title": "Other Co", "snippet": "Unrelated page"},
            "Acme", "acme.com",
        ))
        self.assertTrue(wd._has_conflicting_company_domain(
            "Apex Logistics at apexlogistics.com", "https://evil.com/?ref=apexclimate.io", "apexclimate.io"
        ))

    def test_top_level_contract_and_no_stdout_pii(self):
        html = _ddg_html([
            ("Northgrid Energy | Press", "https://northgrid.io/newsroom/launch",
             "Northgrid Energy (northgrid.io) founded by Maya West and Alex Park."),
            ("LinkedIn", "https://www.linkedin.com/in/ignored-wall", "Maya West, Founder"),
        ])
        press_html = (
            "<html><body><p>Maya West, Co-Founder &amp; CEO at Northgrid Energy "
            "(maya.west@northgrid.io).</p>"
            "<p>Sarah Lee, Recruiter at Northgrid Energy (sarah.lee@northgrid.io).</p></body></html>"
        )

        def fetch(url, headers=None, params=None, timeout=None):
            if url.startswith("https://api.github.com/"):
                return _resp(404, "", url=url)
            if url.startswith(wd.DDG_HTML_URL):
                return _resp(200, html, headers={"content-type": "text/html"}, url=url)
            if url == "https://northgrid.io/newsroom/launch":
                return _resp(200, press_html, headers={"content-type": "text/html"}, url=url)
            raise AssertionError(f"unexpected URL {url}")

        buf = io.StringIO()
        with redirect_stdout(buf):
            out = wd.discover_web_contacts(
                "northgrid.io", "Northgrid Energy", target_role="founder",
                fetch_fn=fetch, is_safe_url=lambda _u: True, env={},
                max_queries=1, max_github_requests=2, max_press_pages=2,
            )
        self.assertEqual(buf.getvalue(), "")
        for key in (
            "people", "excluded_people", "emails", "email_sources",
            "excluded_emails", "company_linkedin_url", "source_urls", "statuses",
        ):
            self.assertIn(key, out)
        self.assertEqual(out["emails"], ["maya.west@northgrid.io"])
        self.assertEqual(out["excluded_emails"], ["sarah.lee@northgrid.io"])
        self.assertEqual(out["statuses"]["press"], "ok")
        self.assertEqual(out["statuses"]["ddg"], "ok")
        self.assertTrue(all(p["email_status"] in {"unverified", "unknown"} for p in out["people"]))
        self.assertTrue(all(
            p["provider"] not in {"jd_consensus", "jd_direct", "jd_founder"}
            for p in out["people"]
        ))

    def test_company_pages_excludes_team_and_captures_rendered_about_markdown(self):
        def fetch(url, **kwargs):
            if url == "https://northgrid.io/team":
                return _resp(200, "<html><body><p>Previously at a team of 500 employees.</p></body></html>",
                             headers={"content-type": "text/html"}, url=url)
            if url == "https://northgrid.io/about/careers":
                return _resp(200, "<html><body><p>We have 999 employees.</p></body></html>",
                             headers={"content-type": "text/html"}, url=url)
            if url == "https://northgrid.io/about":
                return _resp(200, "<html><body><div>Loading</div></body></html>",
                             headers={"content-type": "text/html"}, url=url)
            if url == "https://northgrid.io/about-us/":
                return _resp(200, "<html><body><div></div></body></html>",
                             headers={"content-type": "text/html"}, url=url)
            if "tinyfish" in url:
                target = kwargs["json"]["urls"][0]
                return _resp(200, json.dumps({"results": [
                    {"url": target, "text": "We employ 24 employees building microgrids."}
                ]}), headers={"content-type": "application/json"}, url=url)
            if "firecrawl" in url:
                target = kwargs["json"]["url"]
                return _resp(200, json.dumps({"data": {
                    "metadata": {"url": target}, "markdown": "We are 31 employees worldwide."
                }}), headers={"content-type": "application/json"}, url=url)
            return _resp(404, "", url=url)

        pr = wd.discover_press_release_hints(
            [
                "https://northgrid.io/team",
                "https://northgrid.io/about/careers",
                "https://northgrid.io/about",
                "https://northgrid.io/about-us/",
            ],
            company_name="Northgrid", domain="northgrid.io",
            fetch_fn=fetch, is_safe_url=lambda _u: True,
            state={"search_budget": wd.SearchBudget()},
            env={"TINYFISH_API_KEY": "t"}, max_pages=4,
        )
        pages = pr.get("company_pages") or []
        self.assertFalse(any("/team" in u or "/about/careers" in u for u, _ in pages))
        self.assertTrue(any(u == "https://northgrid.io/about" and "24 employees" in t for u, t in pages))
        self.assertTrue(any(u == "https://northgrid.io/about-us/" and "24 employees" in t for u, t in pages))

        # Firecrawl markdown on /company is also appended when tinyfetch is absent.
        pr_fc = wd.discover_press_release_hints(
            ["https://northgrid.io/about"],
            company_name="Northgrid", domain="northgrid.io",
            fetch_fn=fetch, is_safe_url=lambda _u: True,
            state={"search_budget": wd.SearchBudget()},
            env={"FIRECRAWL_API_KEY": "f"}, max_pages=1,
        )
        self.assertTrue(any("31 employees" in t for u, t in pr_fc.get("company_pages") or [] if u == "https://northgrid.io/about"))

    def test_search_preserves_query1_renders_script_heavy_spa_and_localized_about(self):
        # 1. queries[1] stays YC/Wellfound/Crunchbase on founder searches; LinkedIn goes to slot 3.
        seen_q = []

        def fetch_q(url, **kw):
            seen_q.append(kw["params"]["query"] if kw.get("params") else kw["json"]["query"])
            return _resp(200, '{"results":[]}')

        res = wd.discover_web_search(
            "northgrid.io", "Northgrid", target_role="founder",
            fetch_fn=fetch_q, is_safe_url=lambda _u: True, sleep_fn=None,
            env={"TINYFISH_API_KEY": "t"}, max_queries=3,
        )
        self.assertIn("site:ycombinator.com", seen_q[1])
        self.assertIn("site:linkedin.com/in/", seen_q[2])
        self.assertEqual(res["provider"], "tinysearch")

        # 2. Inline <script> > 600 chars must NOT block sparse-SPA rendering, and /en/about is captured.
        big_script = "<script>" + ("var x = 1;" * 200) + "</script>"
        calls = []

        def fetch_spa(url, **kw):
            calls.append(url)
            if url == "https://northgrid.io/en/about":
                return _resp(200, f"<html><body>{big_script}<div id='root'></div></body></html>",
                             headers={"content-type": "text/html"}, url=url)
            if "firecrawl" in url:
                return _resp(200, json.dumps({"data": {
                    "metadata": {"url": "https://www.northgrid.io/en/about"},
                    "markdown": "We employ 22 employees. Contact [Maya West](mailto:maya@northgrid.io).",
                }}), headers={"content-type": "application/json"}, url=url)
            return _resp(404, "", url=url)

        pr = wd.discover_press_release_hints(
            ["https://northgrid.io/en/about"],
            company_name="Northgrid", domain="northgrid.io",
            fetch_fn=fetch_spa, is_safe_url=lambda _u: True,
            state={"search_budget": wd.SearchBudget()},
            env={"FIRECRAWL_API_KEY": "f"}, max_pages=1,
        )
        self.assertTrue(any("firecrawl" in u for u in calls))
        pages = pr.get("company_pages") or []
        self.assertEqual(len(pages), 1)
        self.assertIn("22 employees", pages[0][1])
        self.assertIn("maya@northgrid.io", pr["emails"])

    def test_search_budget_tolerates_single_transient_error_and_github_search_isolated(self):
        # Single 500 does not poison provider permanently.
        budget = wd.SearchBudget()
        n = {"i": 0}

        def fetch_flaky(url, **kw):
            n["i"] += 1
            if n["i"] == 1:
                return _resp(500, "boom")
            return _resp(200, '{"results":[{"url":"https://northgrid.io/about","title":"N","snippet":"S"}]}')

        st1, p1 = budget.search("tavily", "k", "q1", deadline=None, sleep_fn=None, fetch_fn=fetch_flaky, is_safe_url=lambda _u: True)
        st2, p2 = budget.search("tavily", "k", "q2", deadline=None, sleep_fn=None, fetch_fn=fetch_flaky, is_safe_url=lambda _u: True)
        self.assertEqual((st1, p1), ("error", None))
        self.assertEqual(st2, "ok")
        self.assertEqual(len(p2), 1)

        # GitHub /search/ rate-limit must NOT block direct /orgs/ probe.
        state = {}

        def fetch_gh(url, **kw):
            if "/search/" in url:
                return _resp(403, "secondary limit", headers={"X-RateLimit-Remaining": "0"}, url=url)
            if url.endswith("/orgs/northgrid-energy"):
                return _resp(200, json.dumps({"login": "northgrid-energy", "name": "Northgrid Energy",
                                              "blog": "https://northgrid.io"}), url=url)
            return _resp(404, "", url=url)

        wd.discover_github("northgrid.io", "Northgrid", fetch_fn=fetch_gh, is_safe_url=lambda _u: True, env={}, state=state)
        self.assertIn("github_search", state["blocked_providers"])
        self.assertNotIn("github", state["blocked_providers"])
        gh2 = wd.discover_github("northgrid.io", "Northgrid Energy", fetch_fn=fetch_gh, is_safe_url=lambda _u: True, env={}, state=state)
        self.assertEqual(gh2["github_org"]["login"], "northgrid-energy")

    def test_climate_csuite_and_founders_inbox_flag(self):
        self.assertEqual(wd._clean_strict_email("founders@northgrid.io", "northgrid.io", allow_founders=True), "founders@northgrid.io")
        self.assertIsNone(wd._clean_strict_email("founders@northgrid.io", "northgrid.io", allow_founders=False))
        people, _, _ = wd._extract_people_from_text_block(
            "Maya West, Chief Sustainability Officer at Northgrid (northgrid.io).",
            company_name="Northgrid", domain="northgrid.io", provider="web_search", source_url="https://northgrid.io/about",
        )
        self.assertEqual(people[0]["title"], "Chief Sustainability Officer")

    def test_shared_circuit_breakers_stop_ddg_errors_and_github_403_storms(self):
        import threading
        state = {"blocked_providers": set()}
        lock = threading.Lock()
        ddg_calls = []

        def fetch_ddg_err(url, **kw):
            ddg_calls.append(url)
            return _resp(500, "server error", url=url)

        res = wd.discover_web_search(
            "a.io", "Alpha", fetch_fn=fetch_ddg_err, is_safe_url=lambda _u: True,
            env={}, max_queries=3, min_delay_sec=0.0, sleep_fn=None, state=state, state_lock=lock,
        )
        self.assertEqual(len(ddg_calls), 2)
        self.assertIn("ddg", state["blocked_providers"])
        res2 = wd.discover_web_search(
            "b.io", "Beta", fetch_fn=fetch_ddg_err, is_safe_url=lambda _u: True,
            env={}, max_queries=3, min_delay_sec=0.0, sleep_fn=None, state=state, state_lock=lock,
        )
        self.assertEqual(res2["status"], "blocked")
        self.assertEqual(len(ddg_calls), 2)
        self.assertEqual(res["status"], "error")

        gh_state = {"blocked_providers": set()}
        gh_calls = []

        def fetch_gh_403(url, **kw):
            gh_calls.append(url)
            return _resp(403, "forbidden", url=url)

        wd.discover_github(
            "a.io", "Alpha", fetch_fn=fetch_gh_403, is_safe_url=lambda _u: True,
            env={}, max_requests=6, state=gh_state, state_lock=lock,
        )
        wd.discover_github(
            "b.io", "Beta", fetch_fn=fetch_gh_403, is_safe_url=lambda _u: True,
            env={}, max_requests=6, state=gh_state, state_lock=lock,
        )
        self.assertIn("github", gh_state["blocked_providers"])
        calls_after_trip = len(gh_calls)
        wd.discover_github(
            "c.io", "Gamma", fetch_fn=fetch_gh_403, is_safe_url=lambda _u: True,
            env={}, max_requests=6, state=gh_state, state_lock=lock,
        )
        self.assertEqual(len(gh_calls), calls_after_trip)

    def test_api_status_ok_not_overwritten_by_budget_exhausted_and_skip_ddg(self):
        budget = wd.SearchBudget()
        budget.remaining["tinysearch"] = 1
        calls = []

        def fetch(url, **kwargs):
            calls.append(url)
            if "tinyfish" in url:
                return _resp(200, json.dumps({"results": [
                    {"url": "https://assystem.com/team", "title": "Assystem",
                     "snippet": "Claire Martin, Director of Electrical Engineering. claire.martin@assystem.com"}
                ]}))
            return _resp(200, '{"results":[]}')

        res = wd.discover_web_search(
            "assystem.com", "Assystem", target_role="hiring_manager",
            departments=("Engineering",), fetch_fn=fetch, is_safe_url=lambda _u: True,
            env={"TINYFISH_API_KEY": "tiny", "SKIP_DDG": "true"},
            max_queries=2, sleep_fn=None, state={"search_budget": budget},
        )
        self.assertEqual(res["api_statuses"]["tinysearch"], "ok")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
