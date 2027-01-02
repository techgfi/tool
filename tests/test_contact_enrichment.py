import csv
import io
import json
import os
import re
import socket
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from unittest.mock import MagicMock, patch

import contact_enrichment as ce
import enrichment_report as er
import zoho_sync as zs


def _fake_resp(status_code=200, json_data=None, text="", headers=None, content=None):
    r = MagicMock()
    r.status_code = status_code
    r.json.return_value = {} if json_data is None else json_data
    r.text = text
    if content is not None:
        r.content = content
    elif json_data is not None:
        r.content = json.dumps(json_data).encode("utf-8")
    else:
        r.content = text.encode("utf-8")
    r.headers = {"Content-Type": "application/json"} if headers is None else headers
    r.encoding = "utf-8"
    r.iter_content.return_value = [r.content] if r.content else []
    return r


class _FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _FakeSupabaseTable:
    def __init__(self, name, store, fail_on=None):
        self.name = name
        self.store = store
        self.fail_on = fail_on or set()
        self._op = None
        self._payload = None
        self._in_filters = {}
        self._range = None

    def select(self, *_args, **_kwargs):
        self._op = "select"
        return self

    def order(self, *_args, **_kwargs):
        return self

    def eq(self, *_args, **_kwargs):
        return self

    def gte(self, *_args, **_kwargs):
        return self

    def lte(self, *_args, **_kwargs):
        return self

    def in_(self, col, vals):
        self._in_filters[col] = list(vals)
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def upsert(self, payload, **_kwargs):
        self._op = "upsert"
        self._payload = payload
        return self

    def insert(self, payload, **_kwargs):
        self._op = "insert"
        self._payload = payload
        return self

    def update(self, payload, **_kwargs):
        self._op = "update"
        self._payload = payload
        return self

    def execute(self):
        self.store.calls.append((self._op, self.name, self._payload, dict(self._in_filters)))
        if (self._op, self.name) in self.fail_on:
            raise RuntimeError(f"Simulated {self._op} failure on {self.name}")
        resp = MagicMock()
        if self._op == "select":
            rows = list(self.store.tables.get(self.name, []))
            for col, vals in self._in_filters.items():
                val_set = set(vals)
                rows = [r for r in rows if r.get(col) in val_set]
            if self._range is not None:
                start, end = self._range
                rows = rows[start : end + 1]
            resp.data = rows
            return resp
        if self._op == "update" and self.name == "company_contacts":
            domains = self._in_filters.get("domain", [])
            self.store.updated_domains.append((list(domains), dict(self._payload or {})))
            resp.data = [{"domain": d} for d in domains]
            return resp
        resp.data = []
        return resp


class _FakeSupabaseDB:
    def __init__(self, tables=None, fail_on=None):
        self.tables = tables or {}
        self.fail_on = fail_on or set()
        self.calls = []
        self.updated_domains = []

    def table(self, name):
        return _FakeSupabaseTable(name, self, fail_on=self.fail_on)

    def write_calls(self):
        return [c for c in self.calls if c[0] in {"upsert", "insert", "update", "delete"}]


class _HTMLAuditParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.external_scripts = []
        self.external_links = []
        self.unsafe_hrefs = []
        self.json_scripts = []
        self.inline_scripts = []
        self.styles = []
        self.svgs = 0
        self._in_script = False
        self._script_type = ""
        self._in_style = False
        self._buf = []

    def handle_starttag(self, tag, attrs):
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "script":
            src = attr_map.get("src", "").strip()
            if src and re.match(r"^(?:https?:)?//", src, re.I):
                self.external_scripts.append(src)
            self._in_script = True
            self._script_type = attr_map.get("type", "").lower()
            self._buf = []
        elif t == "link":
            href = attr_map.get("href", "").strip()
            if href and re.match(r"^(?:https?:)?//", href, re.I):
                self.external_links.append(href)
        elif t == "style":
            self._in_style = True
            self._buf = []
        elif t == "svg":
            self.svgs += 1
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href and not href.startswith("#"):
                if re.match(r"^\s*(?:javascript|data|file|vbscript):", href, re.I):
                    self.unsafe_hrefs.append(href)

    def handle_data(self, data):
        if self._in_script or self._in_style:
            self._buf.append(data)

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "script" and self._in_script:
            text = "".join(self._buf)
            if "application/json" in self._script_type:
                self.json_scripts.append(text)
            elif text.strip():
                self.inline_scripts.append(text)
            self._in_script = False
            self._script_type = ""
            self._buf = []
        elif t == "style" and self._in_style:
            self.styles.append("".join(self._buf))
            self._in_style = False
            self._buf = []


class TestDomainAndGrouping(unittest.TestCase):
    def test_strips_tracking_params_skips_ats_hosts_and_dedupes_multi_name(self):
        jobs = [
            {
                "source_table": "jobs",
                "job_id": 1,
                "company_name": "Acme Solar",
                "company_website": "https://www.acmesolar.in/?ref=growthforimpact.co&utm_source=gfi&utm_medium=web",
                "department": "Engineering",
                "published_at": "2026-12-20",
            },
            {
                "source_table": "jobs",
                "job_id": 2,
                "company_name": "Acme Solar Pvt Ltd",
                "company_website": "https://acmesolar.in/careers?ref=growthforimpact.co&utm_campaign=fall",
                "department": "Operations",
                "published_at": "2026-12-21",
            },
            {
                "source_table": "jobs_sustain",
                "job_id": 3,
                "company_name": "LinkedIn Hosted",
                "company_website": "https://www.linkedin.com/company/foo/?ref=growthforimpact.co",
                "department": "",
                "published_at": "2026-12-21",
            },
            {
                "source_table": "jobs",
                "job_id": 4,
                "company_name": "Greenhouse ATS",
                "company_website": "https://boards.greenhouse.io/somecompany",
                "department": "Product",
                "published_at": "2026-12-22",
            },
            {
                "source_table": "jobs",
                "job_id": 5,
                "company_name": "Lever ATS",
                "company_website": "https://jobs.lever.co/othercompany",
                "department": "Sales",
                "published_at": "2026-12-22",
            },
        ]
        groups, skipped = ce.group_jobs_by_domain(jobs, today=datetime(2026, 12, 29).date())
        self.assertEqual(skipped, 3)
        self.assertEqual(list(groups.keys()), ["acmesolar.in"])
        self.assertEqual(groups["acmesolar.in"]["company_name"], "Acme Solar")
        self.assertEqual(groups["acmesolar.in"]["jobs_30d"], 2)
        self.assertEqual(groups["acmesolar.in"]["departments"], {"Engineering", "Operations"})


class TestSSRFGuard(unittest.TestCase):
    def test_rejects_local_private_metadata_and_non_http_urls(self):
        blocked = [
            "http://localhost/admin",
            "http://sub.localhost/test",
            "http://127.0.0.1:8080/health",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "http://172.16.0.5/metrics",
            "http://192.168.1.10/router",
            "http://[::1]/loopback",
            "http://[::ffff:127.0.0.1]/mapped",
            "file:///etc/passwd",
            "ftp://example.com/data",
            "javascript:alert(1)",
            "https://user:pass@example.com/",
            "https://printer.local/",
            "https://db.internal/",
            "http://intranet/",
            "https://northgrid.io:5555/",
            "https://northgrid.io:abc/",
        ]
        for url in blocked:
            with self.subTest(url=url):
                self.assertFalse(ce.is_safe_public_url(url, resolve_dns=False))

    def test_dns_check_and_redirect_ssrf_blocked(self):
        def _fake_addrinfo(host, *_args, **_kwargs):
            ip = "10.20.30.40" if host == "rebind.example" else "93.184.216.34"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

        with patch.object(ce.socket, "getaddrinfo", side_effect=_fake_addrinfo):
            self.assertFalse(ce.is_safe_public_url("https://rebind.example/", resolve_dns=True))
            self.assertTrue(ce.is_safe_public_url("https://public.example/", resolve_dns=True))

            sess = MagicMock()
            sess.get.return_value = _fake_resp(
                302,
                text="",
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
            final_url, body = ce._safe_get(sess, "https://public.example/")
            self.assertIsNone(final_url)
            self.assertIsNone(body)
            self.assertEqual(sess.get.call_count, 1)

    def test_robots_txt_enforced_after_apex_to_www_redirect(self):
        def _fake_addrinfo(*_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

        requested = []

        def _fake_get(url, **_kwargs):
            requested.append(url)
            if url == "https://acme.example/robots.txt":
                return _fake_resp(200, text="User-agent: *\nAllow: /\n", headers={"Content-Type": "text/plain"})
            if url == "https://acme.example/":
                return _fake_resp(301, text="", headers={"Location": "https://www.acme.example/"})
            if url == "https://www.acme.example/robots.txt":
                return _fake_resp(200, text="User-agent: *\nDisallow: /team\n", headers={"Content-Type": "text/plain"})
            if url == "https://www.acme.example/":
                return _fake_resp(
                    200,
                    text='<html><body><a href="/team">Team</a><a href="/about">About</a></body></html>',
                    headers={"Content-Type": "text/html"},
                )
            if url == "https://www.acme.example/about":
                return _fake_resp(
                    200,
                    text="<html><body><p>We are a team of 40 people.</p></body></html>",
                    headers={"Content-Type": "text/html"},
                )
            return _fake_resp(404, text="", headers={"Content-Type": "text/html"})

        sess = MagicMock()
        sess.get.side_effect = _fake_get
        with patch.object(ce.socket, "getaddrinfo", side_effect=_fake_addrinfo):
            info = ce.crawl_company_site("acme.example", "https://acme.example", session=sess)

        self.assertEqual(requested.count("https://www.acme.example/robots.txt"), 1)
        self.assertNotIn("https://www.acme.example/team", requested)
        self.assertIn("https://www.acme.example/about", requested)
        self.assertEqual(info["employee_count"], 40)

    def test_boilerplate_substrings_and_subdomain_mx_is_not_inherited(self):
        self.assertTrue(ce.is_boilerplate_email("grievances@farmersforforests.org"))
        self.assertTrue(ce.is_boilerplate_email("jllinvestorrelations@jll.com"))
        self.assertTrue(ce.is_boilerplate_email("nexcatalyst-investor@newenergynexus.com"))
        self.assertTrue(ce.is_boilerplate_email("stockholdercommunications@ul.com"))
        self.assertTrue(ce.is_generic_email("reachus@faclon.com"))
        self.assertTrue(ce._looks_like_person_name("Smaël Auam"))
        self.assertFalse(ce._looks_like_person_name("Total Rewards"))

        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(200, {"Status": 0, "Answer": []}),
            _fake_resp(200, {"Status": 0, "Answer": [{"type": 15, "data": "1 aspmx.l.google.com."}]}),
        ]
        self.assertEqual(
            ce.check_mx_details("corporate.agrostar.in", session=sess),
            (False, None, []),
        )
        self.assertEqual(sess.get.call_count, 1)

    @patch("contact_enrichment.is_safe_public_url", return_value=True)
    def test_crawler_honors_unavailable_robots_and_rejects_foreign_redirects(self, _safe):
        for code in (401, 403, 429, 503, 404):
            with self.subTest(code=code):
                sess = MagicMock()
                def get(url, **kwargs):
                    if url.endswith("robots.txt"):
                        return _fake_resp(code)
                    return _fake_resp(302, headers={"Location": "https://www.linkedin.com/company/other"})
                sess.get.side_effect = get
                ce.crawl_company_site("northgrid.io", "https://northgrid.io", session=sess)
                urls = [call.args[0] for call in sess.get.call_args_list]
                self.assertFalse(any("linkedin.com" in u for u in urls))
                self.assertEqual(any(not u.endswith("robots.txt") for u in urls), code == 404)


class TestJDExtractionAndConsensus(unittest.TestCase):
    def test_filters_english_and_german_eu_boilerplate_and_keeps_direct_recruiter(self):
        html = """
        <div>
          <p>Report to Head of Grid Engineering.</p>
          <p>To apply directly, contact Priya Nair at priya.nair@acmesolar.in</p>
          <p>Profile: https://www.linkedin.com/in/priya-nair-hr/?trk=abc</p>
          <p>For reasonable accommodation email hr@acmesolar.in or accessibility@acmesolar.in.</p>
          <p>Privacy questions: privacy@acmesolar.in or dpo@acmesolar.in or no-reply@acmesolar.in</p>
          <p>Datenschutzbeauftragter: datenschutz@acmesolar.in</p>
          <p>Barrierefreiheit und Schwerbehinderung: sbv@acmesolar.in</p>
          <p>Bei Fragen zur Schwerbehinderung wenden Sie sich an inklusion@acmesolar.in</p>
          <p>Schwerbehinderung Hinweis: anna.schmidt@acmesolar.in</p>
          <p>Betriebsrat Kontakt: betriebsrat@acmesolar.in</p>
          <p>Report phishing or scam attempts to fraud@acmesolar.in</p>
        </div>
        """
        res = ce.extract_jd_contacts(html, comp_domain="acmesolar.in")
        self.assertIsNotNone(res)
        self.assertEqual(res["contact_email"], "priya.nair@acmesolar.in")
        self.assertEqual(res["contact_name"], "Priya Nair")
        self.assertEqual(res["contact_linkedin_url"], "https://www.linkedin.com/in/priya-nair-hr")
        self.assertIn("Report to Head of Grid Engineering", res["hiring_clue"])
        self.assertEqual(res["emails"], ["priya.nair@acmesolar.in"])

    def test_drops_email_appearing_only_on_accommodation_line(self):
        text = "Equal opportunity employer. If you need disability accommodations, email talent@bigcorp.com."
        res = ce.extract_jd_contacts(text, comp_domain="bigcorp.com")
        self.assertIsNone(res)

    def test_extracts_mailto_when_not_boilerplate(self):
        html = '<p>Send resume: <a href="mailto:jobs@greengrid.io?subject=Role">email us</a></p>'
        res = ce.extract_jd_contacts(html, comp_domain="greengrid.io")
        self.assertEqual(res["contact_email"], "jobs@greengrid.io")

    def test_extracts_obfuscated_emails_and_skips_prose(self):
        text = (
            "Reach out to Ananya Verma at ananya.verma [at] sunleaf [dot] io.\n"
            "Meet us at office.com for coffee."
        )
        res = ce.extract_jd_contacts(text, comp_domain="sunleaf.io")
        self.assertIsNotNone(res)
        self.assertEqual(res["contact_email"], "ananya.verma@sunleaf.io")
        self.assertEqual(res["emails"], ["ananya.verma@sunleaf.io"])

        text_ger = "Bewerbung an max.mueller (at) klima-tech (dot) de"
        res_ger = ce.extract_jd_contacts(text_ger, comp_domain="klima-tech.de")
        self.assertEqual(res_ger["contact_email"], "max.mueller@klima-tech.de")

    def test_repeated_recruiter_is_not_promoted_to_every_jobs_hiring_manager(self):
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        jobs = [
            {
                "source_table": "jobs",
                "job_id": 101,
                "company_name": "SunLeaf Energy",
                "company_website": "https://sunleaf.io",
                "department": "Engineering",
                "published_at": "2026-12-20",
            },
            {
                "source_table": "jobs",
                "job_id": 102,
                "company_name": "SunLeaf Energy",
                "company_website": "https://sunleaf.io",
                "department": "Operations",
                "published_at": "2026-12-21",
            },
            {
                "source_table": "jobs",
                "job_id": 103,
                "company_name": "SunLeaf Energy",
                "company_website": "https://sunleaf.io",
                "department": "Sales",
                "published_at": "2026-12-22",
            },
        ]
        raw_descs = {
            ("jobs", 101): "Talent acquisition lead: contact Priya Nair at priya.nair@sunleaf.io https://www.linkedin.com/in/priya-sunleaf",
            ("jobs", 102): "Apply directly: email Priya Nair at priya.nair@sunleaf.io",
            ("jobs", 103): "Questions? Email careers@sunleaf.io",
        }
        with patch.object(ce, "check_mx_details", return_value=(True, "Google Workspace", ["aspmx.l.google.com"])):
            results, jd_rows, summary = ce.enrich_from_snapshot(
                jobs,
                raw_descs=raw_descs,
                existing={},
                skip_site_crawl=True,
                skip_wikidata=True,
                dry_run=True,
                max_workers=1,
                now=now,
            )

        self.assertEqual(len(jd_rows), 3)
        self.assertEqual(len(results), 1)
        row = results[0]
        self.assertIsNone(row["primary_email"])
        self.assertIsNone(jd_rows[0]["contact_email"])
        self.assertIsNone(jd_rows[0]["contact_name"])
        self.assertIsNone(jd_rows[0]["hiring_clue"])
        self.assertTrue(all(r["outreach"]["match_status"] == "missing_headcount" for r in jd_rows))
        self.assertEqual(summary["jobs_with_target_email"], 0)
        self.assertIn("mx:Google Workspace", row["notes"])
        self.assertEqual(summary["jd_direct_emails"], 2)
        self.assertEqual(summary["mail_providers"], {"Google Workspace": 1})


class TestJsonLDAndHeadcount(unittest.TestCase):
    def test_parses_jsonld_organization_and_skips_boilerplate_contact_point(self):
        html = """
        <html>
          <head>
            <meta name="description" content="Climate analytics startup with a team of 42 engineers." />
            <script type="application/ld+json">
            {
              "@context": "https://schema.org",
              "@type": "Organization",
              "name": "GreenPulse",
              "email": "hello@greenpulse.io",
              "numberOfEmployees": {"@type": "QuantitativeValue", "minValue": 30, "maxValue": 50},
              "sameAs": [
                "https://twitter.com/greenpulse",
                "https://www.linkedin.com/company/greenpulse/"
              ],
              "contactPoint": [
                {"@type": "ContactPoint", "contactType": "privacy", "email": "dpo@greenpulse.io"},
                {"@type": "ContactPoint", "contactType": "recruiting", "email": "careers@greenpulse.io"}
              ],
              "founder": {
                "@type": "Person",
                "name": "Aarav Mehta",
                "jobTitle": "Co-Founder & CEO",
                "email": "aarav@greenpulse.io",
                "sameAs": ["https://www.linkedin.com/in/aarav-mehta"]
              }
            }
            </script>
          </head>
          <body></body>
        </html>
        """
        parsed = ce.parse_jsonld_and_meta(html)
        self.assertIsNone(parsed["employee_count"])
        self.assertEqual(parsed["company_linkedin_url"], "https://www.linkedin.com/company/greenpulse")
        self.assertEqual(parsed["emails"], ["hello@greenpulse.io", "careers@greenpulse.io"])
        self.assertEqual(len(parsed["people"]), 1)
        self.assertEqual(parsed["people"][0]["name"], "Aarav Mehta")
        self.assertEqual(parsed["people"][0]["email"], "aarav@greenpulse.io")
        self.assertEqual(parsed["people"][0]["linkedin_url"], "https://www.linkedin.com/in/aarav-mehta")
        self.assertIn("team of 42 engineers", parsed["meta_text"])

    def test_headcount_regex_catches_real_sizes_and_rejects_false_positives(self):
        positives = [
            ("We are a team of 45 people building solar grids.", 45),
            ("With over 120 employees worldwide, we move fast.", None),
            ("A 28-person startup transforming carbon accounting.", 28),
            ("Company size: 20-40", None),
            ("Wir beschäftigen 85 Mitarbeiterinnen in Berlin.", 85),
        ]
        for text, expected in positives:
            with self.subTest(text=text):
                self.assertEqual(ce.extract_headcount_from_text(text), expected)

        negatives = [
            "Over 20 years of experience in renewable energy.",
            "Operating in more than 50 countries across Europe and Asia.",
            "We have 50 offices globally.",
            "We have impacted 10,000 people across rural India.",
            "Serving 500,000 people with clean water.",
            "LinkedIn Top Companies List in India under fewer than 5000 employees category.",
            "Operating 500 MW of solar capacity and 2000 MWh storage.",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertIsNone(ce.extract_headcount_from_text(text))

    def test_site_people_and_page_discovery_limits(self):
        html = """
        <html><body>
          <div class="card">
            <h3>Maya Sen</h3>
            <p>Co-Founder & CEO</p>
            <a href="https://www.linkedin.com/in/maya-sen">LinkedIn</a>
            <a href="mailto:maya@acme.io">Email</a>
          </div>
          <p>Former Advisor: John Doe</p>
          <p>Geschäftsführer: Lukas Weber</p>
          <a href="/team">Team</a>
          <a href="/leadership">Leadership</a>
          <a href="/founders">Founders</a>
          <a href="/people">People</a>
          <a href="/about">About</a>
          <a href="/about-us">About Us</a>
          <a href="/contact">Contact</a>
          <a href="/careers">Careers</a>
          <a href="/impressum">Impressum</a>
          <a href="https://otherdomain.com/team">External</a>
        </body></html>
        """
        people = ce.extract_site_people(html, domain="acme.io")
        names = {p["name"] for p in people}
        self.assertIn("Maya Sen", names)
        self.assertIn("Lukas Weber", names)
        self.assertNotIn("John Doe", names)

        urls = ce.discover_site_pages(html, "https://acme.io/", "acme.io", max_pages=8)
        self.assertEqual(len(urls), 7)
        self.assertTrue(all("otherdomain.com" not in u for u in urls))


class TestSizeRankingConfidenceAndMX(unittest.TestCase):
    def test_classify_size_boundaries(self):
        self.assertEqual(ce.classify_size(None), ("unknown", "unknown", False))
        self.assertEqual(ce.classify_size(0), ("unknown", "unknown", False))
        self.assertEqual(ce.classify_size(12), ("startup_lt30", "founder", False))
        self.assertEqual(ce.classify_size(20), ("startup_lt30", "founder", True))
        self.assertEqual(ce.classify_size(29), ("startup_lt30", "founder", True))
        self.assertEqual(ce.classify_size(30), ("mid_30_300", "hiring_manager", True))
        self.assertEqual(ce.classify_size(45), ("mid_30_300", "hiring_manager", True))
        self.assertEqual(ce.classify_size(46), ("mid_30_300", "hiring_manager", False))
        self.assertEqual(ce.classify_size(300), ("mid_30_300", "hiring_manager", False))
        self.assertEqual(ce.classify_size(301), ("enterprise_gt300", "hiring_manager", False))

    def test_startup_picks_founder(self):
        cands = [
            {"name": "Riya", "title": "Talent Acquisition Manager", "email": "riya@s.io", "email_status": "verified", "provider": "apollo"},
            {"name": "Aarav", "title": "Co-Founder & CEO", "email": "aarav@s.io", "email_status": "verified", "provider": "apollo"},
        ]
        out = ce.select_company_contact("startup_lt30", "founder", False, cands, mx_valid=True)
        self.assertEqual(out["primary_name"], "Aarav")
        self.assertEqual(out["primary_email_type"], "founder_or_exec")
        self.assertEqual(out["primary_email_verified"], "verified")
        self.assertEqual(out["confidence"], "high")

    def test_mid_enterprise_picks_matching_team_lead_over_recruiter_for_review(self):
        cands = [
            {"name": "Boss", "title": "Co-Founder & CEO", "email": "boss@m.io", "email_status": "verified", "provider": "apollo"},
            {"name": "Eng Lead", "title": "Head of Engineering", "email": "eng@m.io", "email_status": "verified", "provider": "apollo"},
            {"name": "HR Lead", "title": "HR Manager", "email": "hr.lead@m.io", "email_status": "verified", "provider": "apollo"},
            {"name": "Recruiter", "title": "Senior Talent Acquisition Partner", "email": "ta@m.io", "email_status": "verified", "provider": "apollo"},
        ]
        out = ce.select_company_contact("mid_30_300", "hiring_manager", False, cands,
                                        site_info={"departments": ["Engineering"]}, mx_valid=True)
        self.assertEqual(out["primary_name"], "Eng Lead")
        self.assertEqual(out["primary_email_type"], "direct_named")
        self.assertEqual(out["confidence"], "low")
        self.assertIn("review", out["notes"].lower())

    def test_fuzzy_bucket_keeps_cofounder_and_excludes_recruiter(self):
        cands = [
            {"name": "Founder", "title": "Founder", "email": "f@x.io", "email_status": "verified", "provider": "apollo"},
            {"name": "TA", "title": "Technical Recruiter", "email": "ta@x.io", "email_status": "verified", "provider": "apollo"},
            {"name": "Founder 2", "title": "Co-Founder", "email": "f2@x.io", "email_status": "verified", "provider": "apollo"},
        ]
        out = ce.select_company_contact("startup_lt30", "founder", True, cands, mx_valid=True)
        self.assertEqual(out["primary_name"], "Founder")
        self.assertEqual([c["name"] for c in out["alt_contacts"]], ["Founder 2"])
        self.assertIn("Fuzzy headcount", out["notes"])

    def test_honest_confidence_and_email_verified_tags(self):
        verified = ce.select_company_contact(
            "startup_lt30",
            "founder",
            False,
            [{"name": "A", "title": "Founder", "email": "a@s.io", "email_status": "verified", "provider": "apollo"}],
            mx_valid=True,
        )
        self.assertEqual((verified["primary_email_verified"], verified["confidence"]), ("verified", "high"))

        mx_only = ce.select_company_contact(
            "startup_lt30",
            "founder",
            False,
            [{"name": "B", "title": "Founder", "email": "b@s.io", "email_status": "unverified", "provider": "site_crawl"}],
            mx_valid=True,
        )
        self.assertEqual((mx_only["primary_email_verified"], mx_only["confidence"]), ("mx_valid", "medium"))

        inbox_only = ce.select_company_contact(
            "unknown",
            "unknown",
            False,
            [],
            site_info={"emails": ["careers@acme.io"]},
            mx_valid=True,
        )
        self.assertIsNone(inbox_only["primary_email"])
        self.assertEqual(inbox_only["alt_contacts"][0]["email"], "careers@acme.io")
        self.assertEqual(inbox_only["alt_contacts"][0]["email_status"], "mx_valid")
        self.assertEqual(inbox_only["confidence"], "none")

        li_only = ce.select_company_contact(
            "startup_lt30",
            "founder",
            False,
            [{"name": "Maya", "title": "Founder", "linkedin_url": "https://www.linkedin.com/in/maya-s", "provider": "apollo"}],
            mx_valid=True,
        )
        self.assertEqual(li_only["primary_email_type"], "none")
        self.assertEqual(li_only["primary_email_verified"], "unknown")
        self.assertEqual(li_only["confidence"], "low")
        self.assertIn("linkedin_only", li_only["notes"])

        none_out = ce.select_company_contact("unknown", "unknown", False, [], mx_valid=False)
        self.assertEqual(none_out["primary_email_type"], "none")
        self.assertEqual(none_out["confidence"], "none")

    def test_mx_null_mx_nxdomain_and_provider_detection(self):
        sess = MagicMock()
        # RFC 7505 Null MX ("0 .")
        sess.get.return_value = _fake_resp(200, {"Status": 0, "Answer": [{"type": 15, "data": "0 ."}]})
        self.assertEqual(ce.check_mx_details("nullmx.example", session=sess), (False, None, []))

        # NXDOMAIN
        sess.get.return_value = _fake_resp(200, {"Status": 3, "Answer": []})
        self.assertEqual(ce.check_mx_details("missing.example", session=sess), (False, None, []))

        # Empty answer with NOERROR
        sess.get.return_value = _fake_resp(200, {"Status": 0, "Answer": []})
        self.assertEqual(ce.check_mx_details("nomx.example", session=sess), (False, None, []))

        # Microsoft 365
        sess.get.return_value = _fake_resp(
            200,
            {"Status": 0, "Answer": [{"type": 15, "data": "10 acme-com.mail.protection.outlook.com."}]},
        )
        self.assertEqual(
            ce.check_mx_details("acme.com", session=sess),
            (True, "Microsoft 365", ["acme-com.mail.protection.outlook.com"]),
        )
        self.assertEqual(ce.detect_mail_provider(["mx.zoho.in"]), "Zoho")
        self.assertEqual(ce.detect_mail_provider(["mail.protonmail.ch"]), "Proton")
        self.assertEqual(ce.detect_mail_provider(["mx1.randomhost.net"]), "custom")

    def test_stale_respects_manual_override_and_90_days(self):
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        old = (now - timedelta(days=90)).isoformat()
        day89 = (now - timedelta(days=89)).isoformat()
        ancient = (now - timedelta(days=365)).isoformat()
        self.assertTrue(ce._is_stale(None, 90, now))
        self.assertTrue(ce._is_stale({"enriched_at": old, "manual_override": False}, 90, now))
        self.assertFalse(ce._is_stale({"enriched_at": day89, "manual_override": False}, 90, now))
        self.assertFalse(ce._is_stale({"enriched_at": ancient, "manual_override": True}, 90, now))
        self.assertTrue(ce._is_stale({"enriched_at": "not-a-date", "manual_override": False}, 90, now))


class TestBudgetFallbackAndExports(unittest.TestCase):
    def test_credit_tracker_enforces_limit(self):
        tracker = ce.CreditTracker(db=None, dry_run=True, limits={"hunter": 2.0})
        self.assertTrue(tracker.can_spend("hunter", 1.0))
        tracker.spend("hunter", 1.0)
        tracker.spend("hunter", 1.0)
        self.assertFalse(tracker.can_spend("hunter", 1.0))
        self.assertEqual(tracker.remaining("hunter"), 0.0)

    def test_apollo_403_health_and_search_fallback_to_hunter(self):
        for fail_stage in ("health", "search"):
            with self.subTest(fail_stage=fail_stage):
                tracker = ce.CreditTracker(db=None, dry_run=True, limits={"apollo": 75.0, "hunter": 50.0})
                apollo_sess = MagicMock()
                if fail_stage == "health":
                    apollo_sess.get.return_value = _fake_resp(403, {"error": "forbidden"})
                    expected_status = "http_403_health"
                else:
                    apollo_sess.get.side_effect = [
                        _fake_resp(200, {"is_logged_in": True}),
                        _fake_resp(200, {"organization": {"estimated_num_employees": 120}}),
                    ]
                    apollo_sess.post.return_value = _fake_resp(403, {"error": "plan_required"})
                    expected_status = "http_403_search"

                apollo = ce.ApolloProvider("fake-apollo-key", tracker, session=apollo_sess)
                hunter_sess = MagicMock()
                hunter_sess.get.return_value = _fake_resp(
                    200,
                    {
                        "data": {
                            "emails": [
                                {
                                    "value": "meera@sungrid.in",
                                    "first_name": "Meera",
                                    "last_name": "Rao",
                                    "position": "Talent Acquisition Lead",
                                    "linkedin": "https://www.linkedin.com/in/meera-rao",
                                    "verification": {"status": "valid"},
                                }
                            ]
                        }
                    },
                )
                hunter = ce.HunterProvider("fake-hunter-key", tracker, session=hunter_sess)

                with patch.object(ce, "check_mx", return_value=True):
                    row = ce.enrich_company(
                        "sungrid.in",
                        {"company_name": "SunGrid", "company_website": "https://sungrid.in", "source_table": "jobs", "jobs_30d": 3, "departments": set()},
                        apollo=apollo,
                        hunter=hunter,
                        snov=None,
                        skip_site_crawl=True,
                        skip_wikidata=True,
                    )

                self.assertTrue(apollo.disabled)
                self.assertEqual(tracker.last_status["apollo"], expected_status)
                # Unknown role (health failed before org lookup) skips blind Hunter domain-search.
                self.assertEqual(tracker.run_spend["hunter"], 0.0 if fail_stage == "health" else 1.0)
                self.assertIsNone(row["primary_email"])
                self.assertEqual(row["alt_contacts"], [])
                self.assertEqual(row["confidence"], "none")

    def test_snov_caches_oauth_token_and_disables_on_403(self):
        tracker = ce.CreditTracker(db=None, dry_run=True, limits={"snov": 50.0})
        sess = MagicMock()
        sess.post.side_effect = [
            _fake_resp(200, {"access_token": "snov-tok-1"}),
            _fake_resp(200, {"task_hash": "hash-1"}),
            _fake_resp(403, {"error": "forbidden"}),
        ]
        sess.get.return_value = _fake_resp(
            200, {"status": "completed", "data": {"size": "11-50"}},
        )
        snov = ce.SnovProvider("cid", "csec", tracker, session=sess)
        hc, cands = snov.enrich("greenco.io")
        self.assertIsNone(hc)  # Size straddles 30, so no speculative reveal.
        self.assertEqual(cands, [])
        self.assertFalse(snov.disabled)

        hc2, cands2 = snov.enrich("blocked.io")
        self.assertIsNone(hc2)
        self.assertEqual(cands2, [])
        self.assertTrue(snov.disabled)
        self.assertEqual(tracker.last_status["snov"], "http_403_start")
        # OAuth endpoint called exactly once across both domain lookups.
        oauth_calls = [c for c in sess.post.call_args_list if "oauth/access_token" in c.args[0]]
        self.assertEqual(len(oauth_calls), 1)

    def test_request_with_retry_handles_429_backoff_and_does_not_retry_403(self):
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(429, {"error": "rate_limit"}, headers={"Retry-After": "1.5"}),
            _fake_resp(200, {"ok": True}),
        ]
        with patch.object(ce.time, "sleep") as sleep_mock:
            resp = ce._request_with_retry("get", "https://api.example/x", session=sess, max_retries=2, base_delay=0.5)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(sess.get.call_count, 2)
        sleep_mock.assert_called_once_with(1.5)

        sess403 = MagicMock()
        sess403.get.return_value = _fake_resp(403, {"error": "denied"})
        with patch.object(ce.time, "sleep") as sleep_mock:
            resp = ce._request_with_retry("get", "https://api.example/x", session=sess403, max_retries=2)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(sess403.get.call_count, 1)
        sleep_mock.assert_not_called()

    def test_csv_export_summary_json_and_dry_run_zero_writes(self):
        fake_db = _FakeSupabaseDB(
            tables={
                "jobs_uploadable_wp": [
                    {
                        "source_table": "jobs",
                        "job_id": 1,
                        "company_name": "SunGrid",
                        "company_website": "https://sungrid.in",
                        "department": "Engineering",
                        "published_at": datetime.now(timezone.utc).date().isoformat(),
                    }
                ],
                "company_contacts": [],
                "jobs": [
                    {
                        "id": 1,
                        "original_description": "Reach out to Meera Rao at meera@sungrid.in",
                    }
                ],
            }
        )
        with tempfile.TemporaryDirectory() as td:
            csv_path = os.path.join(td, "sub", "contacts.csv")
            sum_path = os.path.join(td, "sub", "summary.json")
            args = ce.parse_args(
                [
                    "--dry-run", "--skip-site-crawl", "--skip-wikidata",
                    "--skip-free-headcount", "--skip-web-discovery", "--skip-llm",
                    "--max-workers", "1", "--csv-out", csv_path, "--summary-out", sum_path,
                ]
            )
            buf = io.StringIO()
            with patch.object(ce, "check_mx_details", return_value=(True, "Zoho", ["mx.zoho.in"])), \
                 patch.dict(os.environ, {"APOLLO_API_KEY": "", "HUNTER_API_KEY": "", "SNOV_CLIENT_ID": "", "SNOV_CLIENT_SECRET": ""}), \
                 redirect_stdout(buf):
                summary = ce.run_pipeline(args, db=fake_db)

            self.assertEqual(fake_db.write_calls(), [])
            self.assertTrue(summary["dry_run"])
            expected_keys = {
                "generated_at", "dry_run", "live_jobs", "unique_domains", "skipped_no_domain",
                "skipped_fresh_or_override", "jd_contacts_found", "jd_direct_emails",
                "companies_processed", "actionable_contacts", "direct_named_emails",
                "headcount_sources", "mail_providers", "confidence", "email_types",
                "email_verified", "providers", "size_buckets", "mx_valid", "upsert_errors",
                "providers_enabled", "credits_spent_this_run", "provider_status",
            }
            self.assertTrue(expected_keys.issubset(summary.keys()))

            with open(sum_path, encoding="utf-8") as f:
                disk_summary = json.load(f)
            self.assertEqual(disk_summary["companies_processed"], 1)

            with open(csv_path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                self.assertEqual(reader.fieldnames, ce.CSV_FIELDS)
                rows = list(reader)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["domain"], "sungrid.in")
            self.assertEqual(rows[0]["primary_email"], "")
            self.assertEqual(summary["jobs_with_target_email"], 0)
            self.assertEqual(json.loads(rows[0]["alt_contacts_json"]), [])

            # Also verify alt_contacts_json serialization when alts are present.
            alt_csv = os.path.join(td, "alts.csv")
            ce.write_csv(
                [{
                    "domain": "sungrid.in",
                    "company_name": "SunGrid",
                    "alt_contacts": [{"name": "Alt", "email": "alt@sungrid.in"}],
                }],
                alt_csv,
            )
            with open(alt_csv, newline="", encoding="utf-8") as f:
                alt_rows = list(csv.DictReader(f))
            self.assertEqual(alt_rows[0]["alt_contacts_count"], "1")
            self.assertEqual(json.loads(alt_rows[0]["alt_contacts_json"]), [{"name": "Alt", "email": "alt@sungrid.in"}])


    def test_run_pipeline_imports_real_supabase_helper(self):
        fake_db = MagicMock()
        fake_db.table.return_value.select.return_value.order.return_value.order.return_value.gte.return_value.range.return_value.execute.return_value.data = []
        fake_db.table.return_value.select.return_value.order.return_value.range.return_value.execute.return_value.data = []
        with patch("scraper_utils.create_supabase_from_env", return_value=fake_db) as m:
            summary = ce.run_pipeline(ce.parse_args(["--dry-run", "--days", "30"]))
        m.assert_called_once()
        self.assertEqual(summary["live_jobs"], 0)


class TestZohoSync(unittest.TestCase):
    def test_missing_creds_clean_noop_exit(self):
        buf = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(buf):
            rc = zs.main([])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["skipped"])
        self.assertEqual(payload["reason"], "missing_zoho_credentials")
        self.assertEqual(len(payload["missing"]), 4)

    def test_dc_host_mapping(self):
        self.assertEqual(
            zs.resolve_zoho_hosts("in"),
            ("in", ("https://accounts.zoho.in", "https://sheet.zoho.in")),
        )
        self.assertEqual(
            zs.resolve_zoho_hosts("com"),
            ("com", ("https://accounts.zoho.com", "https://sheet.zoho.com")),
        )
        self.assertEqual(
            zs.resolve_zoho_hosts("eu"),
            ("eu", ("https://accounts.zoho.eu", "https://sheet.zoho.eu")),
        )
        self.assertEqual(
            zs.resolve_zoho_hosts("com.au"),
            ("com.au", ("https://accounts.zoho.com.au", "https://sheet.zoho.com.au")),
        )
        self.assertEqual(
            zs.resolve_zoho_hosts("jp"),
            ("jp", ("https://accounts.zoho.jp", "https://sheet.zoho.jp")),
        )
        with self.assertRaises(ValueError):
            zs.resolve_zoho_hosts("mars")

    def test_oauth_token_cached_across_multiple_batches_and_chunked_le_1000(self):
        clock = _FakeClock()
        sess = MagicMock()
        sess.post.side_effect = [
            _fake_resp(200, {"access_token": "tok-abc-123", "expires_in": 3600}),
            _fake_resp(200, {"status": "success"}),
            _fake_resp(200, {"status": "success"}),
            _fake_resp(200, {"status": "success"}),
        ]
        sess.get.side_effect = [
            _fake_resp(200, {"status": "success", "range_details": []}),
            _fake_resp(200, {"status": "success", "records": []}),
        ]

        client = zs.ZohoSheetClient(
            client_id="cid",
            client_secret="csec",
            refresh_token="rtok",
            workbook_id="wb123",
            dc="eu",
            session=sess,
            min_interval_sec=0.0,
            sleep_fn=lambda _s: None,
            clock_fn=clock,
        )
        rows = [
            {
                "domain": f"co{i}.example",
                "company_name": f"Co {i}",
                "jobs_30d": 1,
                "updated_at": "2026-12-29T10:00:00Z",
                "synced_to_zoho_at": None,
            }
            for i in range(2500)
        ]
        db = _FakeSupabaseDB(tables={"company_contacts": rows})
        summary = zs.sync_to_zoho(db=db, client=client, batch_size=1500)

        self.assertEqual(summary["batches_succeeded"], 3)
        self.assertEqual(summary["batches_failed"], 0)
        self.assertEqual(summary["rows_synced"], 2500)
        self.assertEqual(client.token_refreshes, 1)

        oauth_posts = [c for c in sess.post.call_args_list if "accounts.zoho.eu/oauth/v2/token" in c.args[0]]
        add_posts = [c for c in sess.post.call_args_list if "sheet.zoho.eu/api/v2/wb123?method=worksheet.records.add" in c.args[0]]
        self.assertEqual(len(oauth_posts), 1)
        self.assertEqual(len(add_posts), 3)
        batch_sizes = [len(json.loads(c.kwargs["data"]["json_data"])) for c in add_posts]
        self.assertEqual(batch_sizes, [1000, 1000, 500])
        self.assertTrue(all(sz <= 1000 for sz in batch_sizes))

        # Direct guard on add_records > 1000
        with self.assertRaises(ValueError):
            client.add_records([{"Domain": f"d{i}.com"} for i in range(1001)])

    def test_partial_batch_failure_updates_synced_at_only_for_succeeded_batches(self):
        rows = [
            {"domain": "a.io", "company_name": "A", "updated_at": "2026-12-29T10:00:00Z", "synced_to_zoho_at": None},
            {"domain": "b.io", "company_name": "B", "updated_at": "2026-12-29T10:00:00Z", "synced_to_zoho_at": None},
            {"domain": "c.io", "company_name": "C", "updated_at": "2026-12-29T10:00:00Z", "synced_to_zoho_at": None},
            {"domain": "d.io", "company_name": "D", "updated_at": "2026-12-29T10:00:00Z", "synced_to_zoho_at": None},
        ]
        db = _FakeSupabaseDB(tables={"company_contacts": rows})
        client = MagicMock()
        client.token_refreshes = 1
        client.fetch_headers.return_value = []
        client.fetch_existing_rows.return_value = {}
        client.add_records.side_effect = [
            {"status": "success"},
            zs.ZohoAPIError("Zoho Sheet worksheet.records.add failed with HTTP 500", status_code=500),
        ]

        summary = zs.sync_to_zoho(db=db, client=client, batch_size=2)
        self.assertEqual(summary["batches_succeeded"], 1)
        self.assertEqual(summary["batches_failed"], 1)
        self.assertEqual(summary["rows_synced"], 2)
        self.assertEqual(summary["rows_failed"], 2)
        self.assertEqual(summary["supabase_updated"], 2)
        self.assertEqual(len(db.updated_domains), 1)
        self.assertEqual(db.updated_domains[0][0], ["a.io", "b.io"])
        self.assertIn("synced_to_zoho_at", db.updated_domains[0][1])

    def test_dry_run_writes_nothing_to_zoho_or_supabase(self):
        rows = [
            {"domain": "a.io", "company_name": "=HYPERLINK('x')", "jobs_30d": "4", "employee_count": "25", "updated_at": "2026-12-29T10:00:00Z"}
        ]
        db = _FakeSupabaseDB(tables={"company_contacts": rows})
        client = MagicMock()
        summary = zs.sync_to_zoho(db=db, client=client, dry_run=True)

        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["pending_rows"], 1)
        self.assertEqual(summary["sample_rows"][0]["Company"], "'=HYPERLINK('x')")
        self.assertEqual(summary["sample_rows"][0]["Jobs 30d"], 4)
        self.assertEqual(summary["sample_rows"][0]["Employees"], 25)
        self.assertEqual(db.write_calls(), [])
        client.fetch_existing_rows.assert_not_called()
        client.add_records.assert_not_called()
        client.update_records.assert_not_called()

    def test_needs_zoho_sync_and_csv_dry_run_without_creds(self):
        self.assertTrue(zs.needs_zoho_sync({"synced_to_zoho_at": None, "updated_at": "2026-12-29T10:00:00Z"}))
        self.assertTrue(zs.needs_zoho_sync({"synced_to_zoho_at": "2026-12-28T10:00:00Z", "updated_at": "2026-12-29T10:00:00Z"}))
        self.assertFalse(zs.needs_zoho_sync({"synced_to_zoho_at": "2026-12-29T10:00:00Z", "updated_at": "2026-12-29T10:00:00Z"}))

        with tempfile.TemporaryDirectory() as td:
            csv_path = os.path.join(td, "contacts.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["domain", "company_name", "jobs_30d"])
                w.writeheader()
                w.writerow({"domain": "a.io", "company_name": "Acme", "jobs_30d": "2"})
            buf = io.StringIO()
            with patch.dict(os.environ, {}, clear=True), redirect_stdout(buf):
                rc = zs.main(["--dry-run", "--mode", "companies", "--csv-in", csv_path])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["dry_run"])
            self.assertEqual(out["pending_rows"], 1)

    def test_401_triggers_single_refresh_and_scrubs_secrets(self):
        clock = _FakeClock()
        sess = MagicMock()
        sess.post.side_effect = [
            _fake_resp(200, {"access_token": "tok-old", "expires_in": 3600}),
            _fake_resp(200, {"access_token": "tok-new", "expires_in": 3600}),
        ]
        sess.get.side_effect = [
            _fake_resp(401, {"error_code": 2401, "error_message": "bad tok-old csec"}),
            _fake_resp(200, {"status": "success", "records": [{"Domain": "a.io", "row_index": 2}]}),
        ]
        client = zs.ZohoSheetClient(
            "cid", "csec", "rtok", "wb1", dc="in", session=sess,
            min_interval_sec=0.0, sleep_fn=lambda _s: None, clock_fn=clock,
        )
        idx = client.fetch_existing_rows()
        self.assertEqual(idx, {"a.io": 2})
        self.assertEqual(client.token_refreshes, 2)
        scrubbed = client._scrub("oops csec rtok tok-new")
        self.assertNotIn("csec", scrubbed)
        self.assertNotIn("rtok", scrubbed)
        self.assertNotIn("tok-new", scrubbed)

    def test_fetch_existing_rows_paginates_past_1000_and_guards_repeats(self):
        clock = _FakeClock()
        page1 = [{"Domain": f"d{i}.io", "row_index": i + 2} for i in range(1000)]
        page2 = [{"Domain": f"d{i}.io", "row_index": i + 2} for i in range(1000, 2000)]
        page3 = [{"Domain": f"d{i}.io", "row_index": i + 2} for i in range(2000, 2350)]

        sess = MagicMock()
        sess.post.return_value = _fake_resp(200, {"access_token": "tok-page", "expires_in": 3600})
        sess.get.side_effect = [
            _fake_resp(200, {"status": "success", "records": page1}),
            _fake_resp(200, {"status": "success", "records": page2}),
            _fake_resp(200, {"status": "success", "records": page3}),
        ]
        client = zs.ZohoSheetClient(
            "cid", "csec", "rtok", "wb1", dc="in", session=sess,
            min_interval_sec=0.0, sleep_fn=lambda _s: None, clock_fn=clock,
        )
        idx = client.fetch_existing_rows()
        self.assertEqual(len(idx), 2350)
        self.assertEqual(idx["d0.io"], 2)
        self.assertEqual(idx["d2349.io"], 2351)
        self.assertEqual(client.token_refreshes, 1)
        starts = [c.kwargs["params"]["records_start_index"] for c in sess.get.call_args_list]
        counts = [c.kwargs["params"]["count"] for c in sess.get.call_args_list]
        self.assertEqual(starts, ["1", "1001", "2001"])
        self.assertEqual(counts, ["1000", "1000", "1000"])

        # Infinite-loop guard if server ignores records_start_index and repeats page 1.
        sess_loop = MagicMock()
        sess_loop.post.return_value = _fake_resp(200, {"access_token": "tok-loop", "expires_in": 3600})
        sess_loop.get.side_effect = [
            _fake_resp(200, {"status": "success", "records": page1}),
            _fake_resp(200, {"status": "success", "records": page1}),
        ]
        client_loop = zs.ZohoSheetClient(
            "cid", "csec", "rtok", "wb1", dc="in", session=sess_loop,
            min_interval_sec=0.0, sleep_fn=lambda _s: None, clock_fn=clock,
        )
        idx_loop = client_loop.fetch_existing_rows()
        self.assertEqual(len(idx_loop), 1000)
        self.assertEqual(sess_loop.get.call_count, 2)

    def test_verify_headers_exact_trailing_blank_and_mismatch(self):
        expected = [label for label, _ in zs.SHEET_COLUMNS]
        # Blank sheet allowed.
        blank_client = MagicMock()
        blank_client.fetch_headers.return_value = []
        self.assertTrue(zs.verify_headers(blank_client)["blank"])

        # Exact match plus trailing custom note column allowed.
        ok_client = MagicMock()
        ok_client.fetch_headers.return_value = expected + ["Manual Notes"]
        res = zs.verify_headers(ok_client)
        self.assertTrue(res["ok"])
        self.assertFalse(res["blank"])

        # Mismatched header rejected.
        bad_client = MagicMock()
        bad_headers = list(expected)
        bad_headers[1] = "Org Name"
        bad_client.fetch_headers.return_value = bad_headers
        with self.assertRaises(zs.ZohoAPIError) as ctx:
            zs.verify_headers(bad_client)
        self.assertIn("col 2", str(ctx.exception))

    def test_verify_cli_missing_creds_mismatch_and_valid(self):
        buf = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(buf):
            rc = zs.main(["--verify"])
        self.assertEqual(rc, 1)
        out = json.loads(buf.getvalue())
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "missing_zoho_credentials")

        expected = [label for label, _ in zs.SHEET_COLUMNS]
        ok_client = MagicMock()
        ok_client.token_refreshes = 1
        ok_client.fetch_headers.return_value = expected
        ok_res = zs.verify_zoho_setup(client=ok_client, env={"ZOHO_DC": "in"})
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["mode"], "verify")
        self.assertEqual(ok_res["headers_checked"], len(expected))

        bad_client = MagicMock()
        bad_client.fetch_headers.return_value = ["Wrong"] + expected[1:]
        with self.assertRaises(zs.ZohoAPIError):
            zs.verify_zoho_setup(client=bad_client, env={"ZOHO_DC": "in"})

    def test_only_actionable_filters_before_limit(self):
        rows = [
            {"domain": "empty1.io", "company_name": "Empty 1", "primary_email": "", "primary_linkedin_url": "", "updated_at": "2026-12-29T10:00:00Z"},
            {"domain": "email.io", "company_name": "Has Email", "primary_email": "hi@email.io", "primary_linkedin_url": "", "updated_at": "2026-12-29T10:00:00Z"},
            {"domain": "li.io", "company_name": "Has LI", "primary_email": "", "primary_linkedin_url": "https://www.linkedin.com/in/bob", "updated_at": "2026-12-29T10:00:00Z"},
            {"domain": "email2.io", "company_name": "Has Email 2", "primary_email": "yo@email2.io", "primary_linkedin_url": "", "updated_at": "2026-12-29T10:00:00Z"},
        ]
        db = _FakeSupabaseDB(tables={"company_contacts": rows})
        client = MagicMock()
        client.token_refreshes = 1
        client.fetch_headers.return_value = []
        client.fetch_existing_rows.return_value = {}
        summary = zs.sync_to_zoho(db=db, client=client, only_actionable=True, limit=2)
        self.assertEqual(summary["filtered_non_actionable"], 1)
        self.assertEqual(summary["rows_synced"], 2)
        synced_domains = [r["Domain"] for r in client.add_records.call_args.args[0]]
        self.assertEqual(synced_domains, ["email.io", "li.io"])


class TestWikidataAndCreditOpt(unittest.TestCase):
    def test_wikidata_p856_match_extracts_headcount_linkedin_founder_and_ceo(self):
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(200, {"search": [{"id": "Q100"}]}),
            _fake_resp(
                200,
                {
                    "entities": {
                        "Q100": {
                            "labels": {"en": {"value": "GreenGrid"}},
                            "descriptions": {"en": {"value": "renewable energy company"}},
                            "claims": {
                                "P856": [{"mainsnak": {"datavalue": {"value": "https://www.greengrid.io/"}}}],
                                "P1128": [
                                    {
                                        "rank": "normal",
                                        "mainsnak": {"datavalue": {"value": {"amount": "+120"}}},
                                        "qualifiers": {"P585": [{"datavalue": {"value": {"time": "+2022-01-01T00:00:00Z"}}}]},
                                    },
                                    {
                                        "rank": "preferred",
                                        "mainsnak": {"datavalue": {"value": {"amount": "+240"}}},
                                        "qualifiers": {"P585": [{"datavalue": {"value": {"time": "+2025-01-01T00:00:00Z"}}}]},
                                    },
                                ],
                                "P4264": [{"mainsnak": {"datavalue": {"value": "greengrid-io"}}}],
                                "P112": [{"mainsnak": {"datavalue": {"value": {"id": "Q1"}}}}],
                                "P169": [
                                    {
                                        "mainsnak": {"datavalue": {"value": {"id": "Q2"}}},
                                        "qualifiers": {"P582": [{"datavalue": {"value": {"time": "+2023-01-01T00:00:00Z"}}}]},
                                    },
                                    {"mainsnak": {"datavalue": {"value": {"id": "Q3"}}}},
                                ],
                            },
                        }
                    }
                },
            ),
            _fake_resp(
                200,
                {
                    "entities": {
                        "Q1": {
                            "labels": {"en": {"value": "Samuel Osgood"}},
                            "claims": {"P570": [{"mainsnak": {"datavalue": {"value": {"time": "+1813-08-12T00:00:00Z"}}}}]},
                        },
                        "Q3": {"labels": {"en": {"value": "Rohan Verma"}}, "claims": {}},
                    }
                },
            ),
        ]
        wd = ce.fetch_wikidata_company("greengrid.io", "GreenGrid", session=sess)
        self.assertEqual(wd["qid"], "Q100")
        self.assertEqual(wd["employee_count"], 240)
        self.assertEqual(wd["company_linkedin_url"], "https://www.linkedin.com/company/greengrid-io")
        # For >=30 / CEO present (and P570 deceased), historical P112 founder is skipped.
        people = {p["name"]: p["title"] for p in wd["people"]}
        self.assertEqual(people, {"Rohan Verma": "Chief Executive Officer"})
        # Single batched label lookup (search + entity claims + person labels = 3 GETs total).
        self.assertEqual(sess.get.call_count, 3)

    def test_wikidata_keeps_living_founder_for_small_startup_and_drops_deceased(self):
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(200, {"search": [{"id": "Q300"}]}),
            _fake_resp(
                200,
                {
                    "entities": {
                        "Q300": {
                            "labels": {"en": {"value": "TinySun"}},
                            "descriptions": {"en": {"value": "solar startup"}},
                            "claims": {
                                "P856": [{"mainsnak": {"datavalue": {"value": "https://tinysun.io/"}}}],
                                "P1128": [{"mainsnak": {"datavalue": {"value": {"amount": "+18"}}}}],
                                "P112": [
                                    {"mainsnak": {"datavalue": {"value": {"id": "Q10"}}}},
                                    {"mainsnak": {"datavalue": {"value": {"id": "Q11"}}}},
                                ],
                            },
                        }
                    }
                },
            ),
            _fake_resp(
                200,
                {
                    "entities": {
                        "Q10": {"labels": {"en": {"value": "Priya Nair"}}, "claims": {}},
                        "Q11": {
                            "labels": {"en": {"value": "Arthur Surveyer"}},
                            "claims": {"P570": [{"mainsnak": {"datavalue": {"value": {"time": "+1968-03-11T00:00:00Z"}}}}]},
                        },
                    }
                },
            ),
        ]
        wd = ce.fetch_wikidata_company("tinysun.io", "TinySun", session=sess)
        self.assertEqual(wd["employee_count"], 18)
        self.assertEqual([p["name"] for p in wd["people"]], ["Priya Nair"])

        # Contact-less Wikidata hit still records wikidata:<QID> in notes.
        empty_pick = ce.select_company_contact(
            "enterprise_gt300",
            "hiring_manager",
            False,
            [],
            site_info={"wikidata_qid": "Q300"},
            mx_valid=True,
            mail_provider="Microsoft 365",
        )
        self.assertEqual(empty_pick["confidence"], "none")
        self.assertIn("wikidata:Q300", empty_pick["notes"])

    def test_wikidata_rejects_mismatched_or_missing_p856(self):
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(200, {"search": [{"id": "Q200"}, {"id": "Q201"}]}),
            _fake_resp(
                200,
                {
                    "entities": {
                        "Q200": {
                            "labels": {"en": {"value": "SolarOne"}},
                            "descriptions": {"en": {"value": "company"}},
                            "claims": {"P1128": [{"mainsnak": {"datavalue": {"value": {"amount": "+9000"}}}}]},
                        },
                        "Q201": {
                            "labels": {"en": {"value": "SolarOne"}},
                            "descriptions": {"en": {"value": "company"}},
                            "claims": {
                                "P856": [{"mainsnak": {"datavalue": {"value": "https://solarone-different.org/"}}}],
                                "P1128": [{"mainsnak": {"datavalue": {"value": {"amount": "+500"}}}}],
                            },
                        },
                    }
                },
            ),
            _fake_resp(200, {"search": []}),
        ]
        wd = ce.fetch_wikidata_company("solarone.in", "SolarOne", session=sess)
        self.assertIsNone(wd["qid"])
        self.assertIsNone(wd["employee_count"])
        self.assertEqual(wd["people"], [])

    def test_already_identified_founder_skips_paid_searches(self):
        providers = [MagicMock(disabled=False) for _ in range(3)]
        row = ce.enrich_company(
            "sunleaf.io",
            {"company_name": "SunLeaf", "company_website": "https://sunleaf.io",
             "source_table": "jobs", "jobs_30d": 2, "departments": set()},
            *providers,
            precomputed_mx=(True, "Google Workspace"),
            precomputed_site={"employee_count": 12, "headcount_source": "jsonld"},
            precomputed_wikidata={},
            jd_candidates=[{
                "name": "Priya Nair", "title": "Founder",
                "email": "priya@sunleaf.io", "email_status": "verified",
                "provider": "jd_founder", "source_kind": "jd",
            }],
        )
        for provider in providers:
            provider.enrich.assert_not_called()
        self.assertEqual(row["primary_email"], "priya@sunleaf.io")
        self.assertEqual(row["source_provider"], "jd_founder")

    def test_hunter_email_verifier_half_credit_budget_and_upgrade(self):
        tracker = ce.CreditTracker(db=None, dry_run=True, limits={"hunter": 0.5})
        sess = MagicMock()
        sess.get.return_value = _fake_resp(200, {"data": {"status": "valid"}})
        hunter = ce.HunterProvider("fake-key", tracker, session=sess)

        self.assertEqual(hunter.verify_email("priya@sunleaf.io"), "valid")
        self.assertEqual(tracker.run_spend["hunter"], 0.5)
        # Budget exhausted for a second 0.5-credit check.
        self.assertIsNone(hunter.verify_email("rohan@sunleaf.io"))
        self.assertEqual(tracker.last_status["hunter"], "budget_exhausted")
        self.assertEqual(sess.get.call_count, 1)

    def test_only_missing_flags_refresh_zero_and_manual_override(self):
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        recent = (now - timedelta(days=2)).isoformat()
        manual = {"enriched_at": recent, "manual_override": True, "employee_count": None, "primary_email": None, "primary_linkedin_url": None}
        full = {"enriched_at": recent, "manual_override": False, "employee_count": 50, "primary_email": "a@x.io", "primary_linkedin_url": None}
        no_hc = {"enriched_at": recent, "manual_override": False, "employee_count": None, "primary_email": "a@x.io", "primary_linkedin_url": None}
        no_ct = {"enriched_at": recent, "manual_override": False, "employee_count": 50, "primary_email": None, "primary_linkedin_url": None}

        self.assertFalse(ce._should_process_domain(manual, 0, now, only_missing_headcount=True, only_missing_contacts=True))
        self.assertTrue(ce._should_process_domain(full, 0, now))
        self.assertFalse(ce._should_process_domain(full, 90, now, only_missing_headcount=True))
        self.assertTrue(ce._should_process_domain(no_hc, 90, now, only_missing_headcount=True))
        self.assertFalse(ce._should_process_domain(no_hc, 90, now, only_missing_contacts=True))
        self.assertTrue(ce._should_process_domain(no_ct, 90, now, only_missing_contacts=True))

        parsed = ce.parse_args(["--skip-wikidata", "--only-missing-headcount", "--only-missing-contacts", "--refresh-days", "0"])
        self.assertTrue(parsed.skip_wikidata)
        self.assertTrue(parsed.only_missing_headcount)
        self.assertTrue(parsed.only_missing_contacts)
        self.assertEqual(parsed.refresh_days, 0)

    def test_crawl_continues_after_first_founder_and_respects_deadline(self):
        def _fake_addrinfo(*_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

        requested = []

        def _fake_get_complete(url, **_kwargs):
            requested.append(url)
            if url.endswith("/robots.txt"):
                return _fake_resp(200, text="User-agent: *\nAllow: /\n", headers={"Content-Type": "text/plain"})
            return _fake_resp(
                200,
                text=(
                    '<html><head><script type="application/ld+json">'
                    '{"@type":"Organization","numberOfEmployees":14,"founder":'
                    '{"name":"Maya Sen","jobTitle":"CEO","email":"maya@fastco.io"}}'
                    '</script></head><body><a href="mailto:maya@fastco.io">Maya</a><a href="/team">Team</a></body></html>'
                ),
                headers={"Content-Type": "text/html"},
            )

        sess = MagicMock()
        sess.get.side_effect = _fake_get_complete
        with patch.object(ce.socket, "getaddrinfo", side_effect=_fake_addrinfo):
            info = ce.crawl_company_site("fastco.io", "https://fastco.io", session=sess)
        self.assertGreater(info["pages_fetched"], 1)
        self.assertEqual(ce.role_category(info["people"][0]["title"]), "founder")
        self.assertIn("https://fastco.io/team", requested)

        # Deadline exceeded skips remaining discovered pages.
        requested.clear()
        sess2 = MagicMock()
        sess2.get.side_effect = lambda url, **_kw: (
            requested.append(url) or (
                _fake_resp(200, text="User-agent: *\nAllow: /\n", headers={"Content-Type": "text/plain"})
                if url.endswith("/robots.txt")
                else _fake_resp(200, text='<html><body><a href="/team">Team</a><a href="/about">About</a></body></html>', headers={"Content-Type": "text/html"})
            )
        )
        fake_mono = iter([100.0, 130.0, 130.0])
        with patch.object(ce.socket, "getaddrinfo", side_effect=_fake_addrinfo), \
             patch.object(ce.time, "monotonic", side_effect=lambda: next(fake_mono, 130.0)):
            info2 = ce.crawl_company_site("slowco.io", "https://slowco.io", session=sess2, deadline_sec=10.0)
        self.assertEqual(info2["pages_fetched"], 0)
        self.assertNotIn("https://slowco.io/team", requested)


class TestEnrichmentReport(unittest.TestCase):
    def test_self_contained_html_kpis_svgs_and_zero_external_cdns(self):
        rows = [
            {
                "domain": "alpha.io",
                "company_name": "Alpha Solar",
                "company_website": "https://alpha.io",
                "jobs_30d": 5,
                "employee_count": 20,
                "size_bucket": "startup_lt30",
                "primary_name": "Aarav",
                "primary_title": "Founder",
                "primary_email": "aarav@alpha.io",
                "primary_email_type": "founder_or_exec",
                "primary_email_verified": "verified",
                "primary_linkedin_url": "https://www.linkedin.com/in/aarav",
                "mx_valid": True,
                "source_provider": "apollo",
                "confidence": "high",
                "alt_contacts_json": json.dumps([{"name": "Alt", "email": "alt@alpha.io"}]),
            },
            {
                "domain": "beta.io",
                "company_name": "Beta Grid",
                "company_website": "https://beta.io",
                "jobs_30d": 2,
                "employee_count": 100,
                "size_bucket": "mid_30_300",
                "primary_name": "Maya",
                "primary_title": "Recruiter",
                "primary_email": "",
                "primary_email_type": "none",
                "primary_email_verified": "unknown",
                "primary_linkedin_url": "https://www.linkedin.com/in/maya",
                "mx_valid": True,
                "source_provider": "jd_consensus",
                "confidence": "low",
                "alt_contacts_json": "[]",
            },
        ]
        summary = {"dry_run": True, "live_jobs": 7, "days": 30}
        html_doc = er.build_report_html(rows, summary=summary, title="Test Dashboard")

        parser = _HTMLAuditParser()
        parser.feed(html_doc)
        self.assertEqual(parser.external_scripts, [])
        self.assertEqual(parser.external_links, [])
        self.assertEqual(parser.unsafe_hrefs, [])
        self.assertGreaterEqual(parser.svgs, 3)
        self.assertFalse(any(re.search(r"@import\s+url\(\s*['\"]?(?:https?:)?//", s, re.I) for s in parser.styles))
        self.assertIn("Test Dashboard", html_doc)
        self.assertIn("Dry run", html_doc)
        self.assertIn("Live jobs covered", html_doc)
        self.assertIn("Unique domains", html_doc)
        self.assertIn("Actionable contacts", html_doc)
        self.assertIn("Direct named emails", html_doc)
        self.assertIn("Verified / MX valid", html_doc)
        self.assertIn("LinkedIn-only leads", html_doc)
        # Ensure inline JS never assigns innerHTML.
        self.assertFalse(any("innerHTML" in js for js in parser.inline_scripts))

        # Embedded JSON decodes cleanly with expected counts.
        decoded = [json.loads(block) for block in parser.json_scripts]
        row_blob = next(d for d in decoded if isinstance(d, list))
        self.assertEqual(len(row_blob), 2)

    def test_strict_xss_escaping_and_script_breakout_protection(self):
        xss = "<script>alert(1)</script>"
        breakout = "</script><img src=x onerror=alert(2)>\u2028\u2029"
        rows = [
            {
                "domain": "evil.example",
                "company_name": f"Acme {xss}",
                "notes": f"Note {breakout}",
                "primary_name": f"Bob {xss}",
                "primary_title": "Founder",
                "primary_email": "bob@evil.example",
                "primary_email_type": "founder_or_exec",
                "primary_email_verified": "verified",
                "confidence": "high",
                "alt_contacts_json": json.dumps([
                    {"name": xss, "title": breakout, "email": "x@evil.example", "linkedin_url": "javascript:alert(3)"}
                ]),
            }
        ]
        html_doc = er.build_report_html(rows, summary=None, title=f"Report {xss}")
        self.assertNotIn("<script>alert(1)</script>", html_doc)
        self.assertNotIn("<img src=x onerror=alert(2)>", html_doc)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_doc)

        parser = _HTMLAuditParser()
        parser.feed(html_doc)
        self.assertEqual(parser.unsafe_hrefs, [])
        row_blob = next(json.loads(b) for b in parser.json_scripts if isinstance(json.loads(b), list))
        # Ensure breakout sequence is escaped in raw JSON script block.
        raw_row_script = next(b for b in parser.json_scripts if "evil.example" in b)
        self.assertNotIn("</script>", raw_row_script.lower())
        self.assertNotIn("\u2028", raw_row_script)
        self.assertNotIn("\u2029", raw_row_script)
        self.assertEqual(row_blob[0]["alt_contacts"][0]["linkedin_url"], "")

    def test_rejects_javascript_data_and_file_urls_in_hrefs(self):
        rows = [
            {
                "domain": "badurls.io",
                "company_name": "Bad URLs",
                "company_website": "javascript:alert(1)",
                "primary_linkedin_url": "data:text/html,<script>alert(2)</script>",
                "company_linkedin_url": "file:///etc/passwd",
                "alt_contacts_json": json.dumps([{"name": "Alt", "linkedin_url": "javascript:void(0)"}]),
            }
        ]
        html_doc = er.build_report_html(rows)
        parser = _HTMLAuditParser()
        parser.feed(html_doc)
        self.assertEqual(parser.unsafe_hrefs, [])
        row_blob = next(json.loads(b) for b in parser.json_scripts if isinstance(json.loads(b), list))
        self.assertEqual(row_blob[0]["company_website"], "")
        self.assertEqual(row_blob[0]["primary_linkedin_url"], "")
        self.assertEqual(row_blob[0]["company_linkedin_url"], "")
        self.assertEqual(row_blob[0]["alt_contacts"][0]["linkedin_url"], "")

    def test_cli_works_with_csv_only_and_malformed_alt_json(self):
        with tempfile.TemporaryDirectory() as td:
            csv_path = os.path.join(td, "contacts.csv")
            out_path = os.path.join(td, "out", "report.html")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=ce.CSV_FIELDS)
                w.writeheader()
                w.writerow({
                    "domain": "solo.io",
                    "company_name": "Solo Co",
                    "jobs_30d": "3",
                    "primary_email": "hi@solo.io",
                    "primary_email_type": "general_inbox",
                    "primary_email_verified": "mx_valid",
                    "confidence": "low",
                    "alt_contacts_json": "{broken-json",
                })
            rc = er.main(["--csv", csv_path, "--out", out_path])
            self.assertEqual(rc, 0)
            with open(out_path, encoding="utf-8") as f:
                doc = f.read()
            self.assertIn("Solo Co", doc)
            self.assertIn("Growth For Impact", doc)

    def test_priority_queue_p0_p1_p2_p3_and_filter_pills(self):
        rows = [
            {
                "domain": "p0.io", "company_name": "P0 Co", "jobs_30d": 4,
                "primary_name": "Priya", "primary_email": "priya@p0.io",
                "primary_email_type": "hiring_manager_jd", "primary_email_verified": "verified", "mx_valid": True,
            },
            {
                "domain": "p1.io", "company_name": "P1 Co", "jobs_30d": 3,
                "primary_name": "Aarav", "primary_email": "careers@p1.io",
                "primary_email_type": "general_inbox", "primary_email_verified": "mx_valid",
                "primary_linkedin_url": "https://www.linkedin.com/in/aarav-p1", "mx_valid": True,
            },
            {
                "domain": "p2.io", "company_name": "P2 Co", "jobs_30d": 2,
                "primary_name": "", "primary_email": "careers@p2.io",
                "primary_email_type": "general_inbox", "primary_email_verified": "mx_valid", "mx_valid": True,
            },
            {
                "domain": "p3.io", "company_name": "P3 Co", "jobs_30d": 1,
                "primary_name": "", "primary_email": "", "primary_email_type": "none", "mx_valid": False,
            },
        ]
        html_doc = er.build_report_html(rows, summary=None)
        parser = _HTMLAuditParser()
        parser.feed(html_doc)
        row_blob = next(json.loads(b) for b in parser.json_scripts if isinstance(json.loads(b), list))
        by_dom = {r["domain"]: r["priority"] for r in row_blob}
        self.assertEqual(by_dom, {"p0.io": "p0", "p1.io": "p1", "p2.io": "p2", "p3.io": "p3"})
        self.assertIn("P0 Verified address", html_doc)
        self.assertIn("P1 Connect on LinkedIn", html_doc)
        self.assertIn("P2 Generic inbox", html_doc)
        self.assertIn("P3 Needs research", html_doc)

    def test_draft_modal_mailto_crlf_xss_and_keyboard_shortcuts(self):
        self.assertFalse(er._is_safe_email("a@b.com\r\nBcc:evil@x.com"))
        self.assertFalse(er._is_safe_email("a@b.com%0aBcc:evil@x.com"))
        self.assertFalse(er._is_safe_email("a@b.com\x00"))
        self.assertEqual(er._safe_mailto_url("bad\r\n@x.com", "hi", "body"), "")
        mailto = er._safe_mailto_url("priya@sun.io", "Hello\r\nBcc:evil@x.com", "Line 1\nLine 2")
        self.assertTrue(mailto.startswith("mailto:priya@sun.io?subject="))
        self.assertNotIn("\r", mailto)
        self.assertNotIn("\n", mailto)

        html_doc = er.build_report_html(
            [{"domain": "sun.io", "company_name": "Sun <script>alert(9)</script>", "primary_email": "priya@sun.io", "primary_email_type": "direct_named", "primary_email_verified": "verified"}]
        )
        parser = _HTMLAuditParser()
        parser.feed(html_doc)
        self.assertEqual(parser.external_scripts, [])
        self.assertEqual(parser.external_links, [])
        self.assertFalse(any("innerHTML" in js for js in parser.inline_scripts))
        joined_js = "\n".join(parser.inline_scripts)
        self.assertIn("isSafeEmail", joined_js)
        self.assertIn("buildMailtoUrl", joined_js)
        self.assertIn("keydown", joined_js)

    def test_mail_providers_diagnostics_summary_and_csv_fallback(self):
        rows = [
            {"domain": "a.io", "company_name": "A", "mx_valid": True, "notes": "mx:Google Workspace jd_consensus (2 JDs)"},
            {"domain": "b.io", "company_name": "B", "mx_valid": True, "notes": "mx:Microsoft 365"},
            {"domain": "c.io", "company_name": "C", "mx_valid": False, "last_error": "mx:Timeout"},
        ]
        # CSV-only fallback parses mx:* from notes and skips error tokens.
        csv_only_doc = er.build_report_html(rows, summary=None)
        self.assertIn("Parsed from CSV notes", csv_only_doc)
        self.assertIn("Google Workspace", csv_only_doc)
        self.assertIn("Microsoft 365", csv_only_doc)
        self.assertIn("Missing headcount", csv_only_doc)
        self.assertIn("Domains with errors", csv_only_doc)

        # Summary JSON mail_providers + Wikidata source mix rendered directly.
        rows_wd = rows + [{"domain": "w.io", "company_name": "W", "source_provider": "wikidata", "employee_count": 240, "headcount_source": "wikidata"}]
        sum_doc = er.build_report_html(
            rows_wd,
            summary={"mail_providers": {"Zoho": 3, "Proofpoint": 1}, "headcount_sources": {"wikidata": 1}},
        )
        self.assertIn("Zoho", sum_doc)
        self.assertIn("Proofpoint", sum_doc)
        self.assertIn("Wikidata", sum_doc)


class TestEnrichmentHardening(unittest.TestCase):
    def test_ssrf_blocks_nat64_control_chars_and_pins_real_crawl_session(self):
        import requests

        for url in (
            "http://[64:ff9b::169.254.169.254]/latest/meta-data/",
            "http://[64:ff9b:1::10.0.0.1]/internal",
            "http://example.com\x00.evil/",
            "https://example.com/\r\nX-Injected:1",
            "https://example.com/\x7f",
        ):
            with self.subTest(url=url):
                self.assertFalse(ce.is_safe_public_url(url, resolve_dns=False))

        real_sess = requests.Session()
        try:
            ce._configure_crawl_session(real_sess)
            self.assertFalse(real_sess.trust_env)
            http_adapter = real_sess.adapters["http://"]
            https_adapter = real_sess.adapters["https://"]
            self.assertIsInstance(http_adapter, ce._PinnedPublicIPAdapter)
            self.assertIsInstance(https_adapter, ce._PinnedPublicIPAdapter)
            self.assertIs(
                http_adapter.poolmanager.connection_from_url("http://public.example").ConnectionCls,
                ce._PinnedHTTPConnection,
            )
            self.assertIs(
                https_adapter.poolmanager.connection_from_url("https://public.example").ConnectionCls,
                ce._PinnedHTTPSConnection,
            )
        finally:
            real_sess.close()

        conn = ce._PinnedHTTPConnection("public.example", 80)
        with patch.object(
            ce.socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
        ), patch.object(ce.urllib3_connection, "create_connection", return_value=MagicMock()) as dial:
            conn._new_conn()
        self.assertEqual(dial.call_args.args[0], ("93.184.216.34", 80))

        conn_priv = ce._PinnedHTTPConnection("rebind.example", 80)
        with patch.object(
            ce.socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))],
        ), patch.object(ce.urllib3_connection, "create_connection") as dial:
            with self.assertRaises(ce.NewConnectionError):
                conn_priv._new_conn()
        dial.assert_not_called()

        self.assertEqual(
            ce._resolve_public_ips("[2606:2800:220:1:248:1893:25c8:1946]"),
            ["2606:2800:220:1:248:1893:25c8:1946"],
        )
        self.assertEqual(ce._resolve_public_ips("[64:ff9b::169.254.169.254]"), [])

        groups, _ = ce.group_jobs_by_domain(
            [{
                "source_table": "jobs",
                "job_id": 1,
                "company_name": "Acme",
                "company_website": "https://user:pass@www.acme.io:8443/careers?ref=1",
                "published_at": "2026-12-20",
            }],
            today=datetime(2026, 12, 29).date(),
        )
        self.assertEqual(groups["acme.io"]["company_website"], "https://www.acme.io")

    def test_smoke_test_provider_auth_redirects_and_preflight_suppression(self):
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(200, {"is_logged_in": True}),
            _fake_resp(200, {"data": {"requests": {"searches": {"available": 42}}}}),
        ]
        sess.post.return_value = _fake_resp(200, {"access_token": "tok"})
        with patch.dict(
            os.environ,
            {
                "APOLLO_API_KEY": "ak",
                "HUNTER_API_KEY": "hk",
                "SNOV_CLIENT_ID": "sid",
                "SNOV_CLIENT_SECRET": "ssec",
            },
        ), redirect_stdout(io.StringIO()):
            summary = ce.run_smoke_test(session=sess)
        self.assertTrue(summary["ok"])
        self.assertNotIn("searches_available", summary["providers"]["hunter"])
        self.assertEqual(sess.get.call_args_list[0].kwargs["allow_redirects"], False)
        self.assertEqual(sess.get.call_args_list[1].kwargs["allow_redirects"], False)
        self.assertEqual(sess.get.call_args_list[1].kwargs["headers"], {"X-API-KEY": "hk"})
        self.assertNotIn("params", sess.get.call_args_list[1].kwargs)
        self.assertEqual(sess.post.call_args_list[0].kwargs["allow_redirects"], False)

        tracker = ce.CreditTracker(dry_run=True, limits={"apollo": 5, "snov": 5})
        ap_sess = MagicMock()
        ap_sess.get.return_value = _fake_resp(302, {})
        self.assertFalse(ce.ApolloProvider("ak", tracker, session=ap_sess).check_health())
        self.assertEqual(ap_sess.get.call_args.kwargs["allow_redirects"], False)

        sn_sess = MagicMock()
        sn_sess.post.return_value = _fake_resp(302, {})
        self.assertIsNone(ce.SnovProvider("sid", "ssec", tracker, session=sn_sess)._get_token())
        self.assertEqual(sn_sess.post.call_args.kwargs["allow_redirects"], False)

        bad_db = MagicMock()
        bad_db.table.return_value.select.return_value.range.return_value.execute.side_effect = RuntimeError("secret_detail")
        with self.assertRaises(RuntimeError) as ctx:
            ce.run_pipeline(ce.parse_args([]), db=bad_db)
        self.assertIsNone(ctx.exception.__cause__)
        self.assertNotIn("secret_detail", str(ctx.exception))

    def test_redos_linkedin_slug_and_jd_attribution_fixes(self):
        import time

        evil = "a@b" + "   DOT   c" * 100 + "!"
        t0 = time.monotonic()
        self.assertEqual(ce._deobfuscate_line(evil), evil)
        self.assertLess(time.monotonic() - t0, 0.2)

        long_line = "contact alice@acme.io " + ("x" * 5000)
        self.assertEqual(ce._deobfuscate_line(long_line), long_line)

        self.assertEqual(ce._clean_linkedin('https://www.linkedin.com/in/foo"><script>'), "")
        self.assertEqual(ce._clean_linkedin("https://www.linkedin.com/in/" + ("a" * 129)), "")
        self.assertEqual(
            ce._clean_linkedin("https://www.linkedin.com/in/maya-sen_1"),
            "https://www.linkedin.com/in/maya-sen_1",
        )

        # False positives rejected.
        for text in (
            "Questions: alice@northgrid.io (note: hiring manager is busy)",
            "Questions: alice@northgrid.io (hiring manager is busy)",
            "Questions: alice@northgrid.io (hiring manager is busy",
            "Alice Sen <alice@northgrid.io>, reports to VP Engineering",
            "Reports to: CEO\nAlice Sen\nalice@northgrid.io",
            "Reports to: Engineering Manager\nAlice Sen\nalice@northgrid.io",
        ):
            with self.subTest(text=text):
                res = ce.extract_jd_contacts(text, comp_domain="northgrid.io")
                self.assertIsNotNone(res)
                self.assertNotIn(res["candidates"][0]["title"], {"Hiring Manager", "Reporting Manager"})

        # Valid trailing role labels preserved.
        for text in (
            "alice@northgrid.io, Hiring Manager",
            "alice@northgrid.io (Hiring Manager)",
        ):
            with self.subTest(valid=text):
                res = ce.extract_jd_contacts(text, comp_domain="northgrid.io")
                self.assertEqual(res["candidates"][0]["title"], "Hiring Manager")

        # Token-level _contact_name matching prevents "Al Smith" matching "alex.jones".
        import contact_matching as cm

        self.assertIsNone(
            cm._contact_name("Contact Al Smith or Bob Jones", "alex.jones@northgrid.io")
        )
        self.assertEqual(
            cm._contact_name("Contact Al Smith or Alex Jones", "alex.jones@northgrid.io"),
            "Alex Jones",
        )

        # HTML block separation prevents header/footer/dt/dd boilerplate bleeding.
        html = "<dl><dt>Privacy notice</dt><dd>Contact Maya Sen, maya@northgrid.io</dd></dl>"
        res_html = ce.extract_jd_contacts(html, comp_domain="northgrid.io")
        self.assertEqual(res_html["contact_email"], "maya@northgrid.io")

        # Restriction phrase in company_description marks job restricted.
        _, jd_rows, _ = ce.enrich_from_snapshot(
            [{
                "source_table": "jobs",
                "job_id": 1,
                "company_name": "NorthGrid",
                "company_website": "https://northgrid.io",
                "company_description": "No recruitment agencies please.",
                "published_at": "2026-12-20",
                "is_synced": True,
            }],
            raw_descs={},
            existing=[{"domain": "northgrid.io", "employee_count": 50, "enriched_at": "2026-12-29T00:00:00Z"}],
            skip_site_crawl=True,
            skip_wikidata=True,
            now=datetime(2026, 12, 29, tzinfo=timezone.utc),
        )
        self.assertTrue(jd_rows[0]["outreach"]["restricted"])

    def test_discovery_state_machine_partial_failure_and_cached_checks(self):
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        # Department added during --skip-paid (in departments, not paid_departments) stays eligible.
        existing = {
            "domain": "northgrid.io",
            "company_name": "NorthGrid",
            "employee_count": 80,
            "enriched_at": now.isoformat(),
            "mx_valid": True,
            "discovery": {
                "version": 3,
                "departments": ["Engineering", "Sales"],
                "paid_departments": ["Engineering"],
                "manager_names": [],
                "paid_manager_names": [],
                "paid_attempted_at": now.isoformat(),
                "checks": {},
            },
        }
        info_uncovered = {
            "departments": {"Engineering", "Sales"},
            "search_departments": ["Engineering", "Sales"],
            "manager_names": [],
            "openings": [({"department": "Sales"}, {"domain": "northgrid.io", "candidates": []})],
            "existing": existing,
        }
        self.assertTrue(ce._should_process_domain(existing, 90, now, info=info_uncovered, paid_enabled=True))
        self.assertFalse(ce._should_process_domain(existing, 90, now, info=info_uncovered, paid_enabled=False))

        # Apollo HTTP 500 + Hunter ok_empty: records only Hunter's search_depts, NOT manager_names.
        tracker = ce.CreditTracker(dry_run=True, limits={"apollo": 10, "hunter": 10})
        ap_sess = MagicMock()
        ap_sess.get.return_value = _fake_resp(200, {"is_logged_in": True})
        ap_sess.post.return_value = _fake_resp(500, {"error": "boom"})
        apollo = ce.ApolloProvider("ak", tracker, session=ap_sess)

        hu_sess = MagicMock()
        hu_sess.get.return_value = _fake_resp(200, {"data": {"emails": []}})
        hunter = ce.HunterProvider("hk", tracker, session=hu_sess)

        row = ce.enrich_company(
            "northgrid.io",
            {
                "company_name": "NorthGrid",
                "company_website": "https://northgrid.io",
                "source_table": "jobs",
                "jobs_30d": 1,
                "departments": {"Engineering", "Sales"},
                "search_departments": ["Sales"],
                "manager_names": ["Alice One", "Bob Two", "Cara Three"],
                "existing": existing,
            },
            apollo=apollo,
            hunter=hunter,
            snov=None,
            precomputed_mx=(True, "Google Workspace"),
            precomputed_site={"employee_count": 80, "headcount_source": "jsonld"},
            precomputed_wikidata={},
            refresh_days=90,
            now=now,
        )
        self.assertEqual(row["discovery"]["paid_departments"], ["Engineering", "Sales"])
        self.assertEqual(row["discovery"]["paid_manager_names"], [])

        # Apollo manager_names[:2] cap records only the 2 attempted names, not Cara Three or search_depts.
        tracker2 = ce.CreditTracker(dry_run=True, limits={"apollo": 10})
        ap_sess2 = MagicMock()
        ap_sess2.get.return_value = _fake_resp(200, {"is_logged_in": True})
        ap_sess2.post.side_effect = [
            _fake_resp(200, {"match_confidence": "low", "person": {}}),
            _fake_resp(200, {"match_confidence": "low", "person": {}}),
        ]
        apollo2 = ce.ApolloProvider("ak", tracker2, session=ap_sess2)
        row2 = ce.enrich_company(
            "northgrid.io",
            {
                "company_name": "NorthGrid",
                "company_website": "https://northgrid.io",
                "source_table": "jobs",
                "jobs_30d": 1,
                "departments": {"Engineering"},
                "search_departments": ["Engineering"],
                "manager_names": ["Alice One", "Bob Two", "Cara Three"],
                "existing": {},
            },
            apollo=apollo2,
            hunter=None,
            snov=None,
            precomputed_mx=(True, None),
            precomputed_site={"employee_count": 80, "headcount_source": "jsonld"},
            precomputed_wikidata={},
            refresh_days=90,
            now=now,
        )
        self.assertEqual(row2["discovery"]["paid_manager_names"], ["Alice One", "Bob Two"])
        self.assertEqual(row2["discovery"]["paid_departments"], [])

        # New manager_names only (search_depts == []) during cooldown skips Hunter and Snov.
        ap_sess3 = MagicMock()
        ap_sess3.get.return_value = _fake_resp(200, {"is_logged_in": True})
        ap_sess3.post.return_value = _fake_resp(200, {"match_confidence": "low", "person": {}})
        apollo3 = ce.ApolloProvider("ak", ce.CreditTracker(dry_run=True, limits={"apollo": 5}), session=ap_sess3)
        hu_mock = MagicMock(disabled=False)
        sn_mock = MagicMock(disabled=False)
        ce.enrich_company(
            "northgrid.io",
            {
                "company_name": "NorthGrid",
                "company_website": "https://northgrid.io",
                "source_table": "jobs",
                "jobs_30d": 1,
                "departments": {"Engineering"},
                "search_departments": ["Engineering"],
                "manager_names": ["New Manager"],
                "existing": existing,
            },
            apollo=apollo3,
            hunter=hu_mock,
            snov=sn_mock,
            precomputed_mx=(True, None),
            precomputed_site={"employee_count": 80, "headcount_source": "jsonld"},
            precomputed_wikidata={},
            refresh_days=90,
            now=now,
        )
        hu_mock.enrich.assert_not_called()
        sn_mock.enrich.assert_not_called()

        # Cached invalid verdict applies to site_info["people"] even with Hunter disabled / mx_valid=False.
        old_invalid = {
            **existing,
            "mx_valid": False,
            "discovery": {**existing["discovery"], "checks": {"maya@northgrid.io": "invalid"}},
        }
        row_cached = ce.enrich_company(
            "northgrid.io",
            {
                "company_name": "NorthGrid",
                "company_website": "https://northgrid.io",
                "source_table": "jobs",
                "jobs_30d": 1,
                "departments": set(),
                "existing": old_invalid,
            },
            apollo=None,
            hunter=None,
            snov=None,
            precomputed_mx=(True, None),
            precomputed_site={
                "employee_count": 12,
                "headcount_source": "jsonld",
                "people": [{"name": "Maya Sen", "title": "Founder", "email": "maya@northgrid.io", "provider": "site_crawl"}],
            },
            precomputed_wikidata={},
            refresh_days=90,
            now=now,
        )
        self.assertIsNone(row_cached["primary_email"])

        # <30 startup with paid_attempted_at set & paid_departments=[] is skipped during cooldown.
        startup_existing = {
            **existing,
            "employee_count": 12,
            "discovery": {
                "version": 3,
                "departments": ["Engineering"],
                "paid_departments": [],
                "manager_names": ["Alice One"],
                "paid_manager_names": [],
                "paid_attempted_at": now.isoformat(),
                "checks": {},
            },
        }
        startup_info = {
            "departments": {"Engineering"},
            "search_departments": ["Engineering"],
            "manager_names": ["Alice One"],
            "openings": [({"department": "Engineering"}, {"domain": "northgrid.io", "candidates": []})],
            "existing": startup_existing,
        }
        self.assertFalse(
            ce._should_process_domain(startup_existing, 90, now, info=startup_info, paid_enabled=True, apollo_enabled=True)
        )
        ap_startup = MagicMock(disabled=False)
        hu_startup = MagicMock(disabled=False)
        sn_startup = MagicMock(disabled=False)
        ce.enrich_company(
            "northgrid.io",
            {
                "company_name": "NorthGrid",
                "company_website": "https://northgrid.io",
                "source_table": "jobs",
                "jobs_30d": 1,
                "departments": {"Engineering"},
                "search_departments": ["Engineering"],
                "manager_names": ["Alice One"],
                "existing": startup_existing,
            },
            apollo=ap_startup,
            hunter=hu_startup,
            snov=sn_startup,
            precomputed_mx=(True, None),
            precomputed_site={"employee_count": 12, "headcount_source": "jsonld"},
            precomputed_wikidata={},
            refresh_days=90,
            now=now,
        )
        ap_startup.enrich.assert_not_called()
        hu_startup.enrich.assert_not_called()
        sn_startup.enrich.assert_not_called()

        # Hunter/Snov-only (apollo_enabled=False) with new manager_name only is skipped during cooldown.
        hm_mgr_info = {
            "departments": {"Engineering"},
            "search_departments": ["Engineering"],
            "manager_names": ["New Manager"],
            "openings": [({"department": "Engineering"}, {"domain": "northgrid.io", "candidates": []})],
            "existing": existing,
        }
        hm_existing_done = {
            **existing,
            "discovery": {**existing["discovery"], "paid_departments": ["Engineering", "Sales"]},
        }
        self.assertFalse(
            ce._should_process_domain(
                hm_existing_done, 90, now, info=hm_mgr_info, paid_enabled=True, apollo_enabled=False
            )
        )
        self.assertTrue(
            ce._should_process_domain(
                hm_existing_done, 90, now, info=hm_mgr_info, paid_enabled=True, apollo_enabled=True
            )
        )

    def test_headcount_precedence_subdomain_mx_verify_and_verify_cap(self):
        self.assertIsNone(ce.extract_headcount_from_text("Join our marketing team of 5 people."))
        self.assertIsNone(ce.extract_headcount_from_text("We work with partners with 15 employees."))

        # Authoritative counts beat weak prose/JD outliers across the 30 boundary
        # while keeping the weak claim in discovery.headcount_claims.
        for src in ("wikidata", "snov"):
            with self.subTest(src=src):
                row = ce.enrich_company(
                    "big.io",
                    {
                        "company_name": "Big",
                        "company_website": "https://big.io",
                        "source_table": "jobs",
                        "jobs_30d": 1,
                        "departments": set(),
                        "existing": {"employee_count": 2000, "headcount_source": src},
                    },
                    None, None, None,
                    precomputed_mx=(True, None),
                    precomputed_site={"employee_count": 5, "headcount_source": "site_text"},
                    precomputed_wikidata={},
                )
                self.assertEqual((row["employee_count"], row["headcount_source"]), (2000, src))
                self.assertEqual(row["discovery"]["headcount_claims"]["site_text"], [5])

        row_wd = ce.enrich_company(
            "wd.io",
            {
                "company_name": "WD",
                "company_website": "https://wd.io",
                "source_table": "jobs",
                "jobs_30d": 1,
                "departments": set(),
                "job_description": {8},
            },
            None, None, None,
            precomputed_mx=(True, None),
            precomputed_site={},
            precomputed_wikidata={"qid": "Q1", "employee_count": 5000},
        )
        self.assertEqual((row_wd["employee_count"], row_wd["headcount_source"]), (5000, "wikidata"))
        self.assertEqual(row_wd["discovery"]["headcount_claims"]["job_description"], [8])

        # Subdomain MX False still verifies allowed parent-domain email via parent MX check, capped at 3.
        hunter = MagicMock(disabled=False)
        hunter.name = "hunter"
        hunter.verify_email.return_value = "valid"
        hunter.enrich.return_value = []
        people = [
            {"name": f"Founder {i}", "title": "Founder", "email": f"f{i}@target.com", "provider": "site_crawl"}
            for i in range(5)
        ]
        with patch.object(ce, "check_mx_details", return_value=(True, "Microsoft 365", [])) as mx_mock:
            row_sub = ce.enrich_company(
                "corporate.target.com",
                {
                    "company_name": "Target",
                    "company_website": "https://corporate.target.com",
                    "source_table": "jobs",
                    "jobs_30d": 1,
                    "departments": set(),
                },
                None, hunter, None,
                precomputed_mx=(False, None),
                precomputed_site={"employee_count": 10, "headcount_source": "jsonld", "people": people},
                precomputed_wikidata={},
            )
        mx_mock.assert_called_once_with("target.com", session=None)
        self.assertEqual(hunter.verify_email.call_count, 3)
        self.assertFalse(row_sub["mx_valid"])

    def test_save_jobs_dedupe_bool_receipt_incremental_flush_and_company_failure(self):
        # Boolean True must NOT be accepted as int receipt 1.
        db_bool = MagicMock()
        db_bool.rpc.return_value.execute.return_value.data = True
        changed, errors = ce._save_jobs(
            db_bool,
            [{"source_table": "jobs", "job_id": 1}, {"source_table": "jobs", "job_id": 1}],
        )
        self.assertEqual((changed, errors), (0, 1))
        sent_batch = db_bool.rpc.call_args.args[1]["p_rows"]
        self.assertEqual(len(sent_batch), 1)

        # Incremental flush saves healthy company's jobs even when another company's upsert fails.
        saved_batches = []

        def _fake_save_company(_db, row, _existing):
            if row["domain"] == "fail.io":
                raise RuntimeError("conflict")
            return {**row, "updated_at": "2026-12-29T12:00:00+00:00"}

        def _fake_save_jobs(_db, rows):
            saved_batches.append([(r["source_table"], r["job_id"], r["domain"]) for r in rows])
            return len(rows), 0

        jobs = [
            {
                "source_table": "jobs", "job_id": 1, "company_name": "Good",
                "company_website": "https://good.io", "published_at": "2026-12-20", "is_synced": True,
            },
            {
                "source_table": "jobs", "job_id": 2, "company_name": "Fail",
                "company_website": "https://fail.io", "published_at": "2026-12-20", "is_synced": True,
            },
        ]
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "_save_company", side_effect=_fake_save_company), \
             patch.object(ce, "_save_jobs", side_effect=_fake_save_jobs):
            results, _, summary = ce._run_enrichment_core(
                jobs,
                {},
                {},
                dry_run=False,
                skip_site_crawl=True,
                skip_wikidata=True,
                skip_free_headcount=True,
                skip_web_discovery=True,
                skip_llm=True,
                max_workers=1,
                db=MagicMock(),
                now=datetime(2026, 12, 29, 12, tzinfo=timezone.utc),
            )
        self.assertEqual([r["domain"] for r in results], ["good.io"])
        self.assertEqual(saved_batches, [[("jobs", 1, "good.io")]])
        self.assertEqual(summary["companies_processed"], 1)
        self.assertEqual(summary["company_write_failures"], 1)
        self.assertEqual(summary["upsert_errors"], 1)

        # Bounded JSON helper rejects oversized Content-Length responses.
        resp = ce.requests.Response()
        resp.status_code = 200
        resp.headers["Content-Length"] = str(ce.MAX_DOH_BYTES + 1)
        self.assertIsNone(ce._read_bounded_json(resp, ce.MAX_DOH_BYTES))

        # Soft runtime budget stops Step 3 cleanly while preserving flushed work.
        clock = _FakeClock(start=100.0)
        budget_batches = []

        def _budget_save_company(_db, row, _existing):
            clock.advance(20.0)
            return {**row, "updated_at": "2026-12-29T12:00:00+00:00"}

        def _budget_save_jobs(_db, rows):
            budget_batches.append([r["domain"] for r in rows])
            return len(rows), 0

        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce.time, "monotonic", side_effect=clock), \
             patch.object(ce, "_save_company", side_effect=_budget_save_company), \
             patch.object(ce, "_save_jobs", side_effect=_budget_save_jobs):
            b_results, _, b_summary = ce._run_enrichment_core(
                [
                    {
                        "source_table": "jobs", "job_id": 1, "company_name": "Alpha",
                        "company_website": "https://alpha.io", "published_at": "2026-12-20", "is_synced": True,
                    },
                    {
                        "source_table": "jobs", "job_id": 2, "company_name": "Beta",
                        "company_website": "https://beta.io", "published_at": "2026-12-20", "is_synced": True,
                    },
                ],
                {},
                {},
                dry_run=False,
                skip_site_crawl=True,
                skip_wikidata=True,
                skip_free_headcount=True,
                skip_web_discovery=True,
                skip_llm=True,
                max_workers=1,
                runtime_budget_sec=10.0,
                db=MagicMock(),
                now=datetime(2026, 12, 29, 12, tzinfo=timezone.utc),
            )
        self.assertTrue(b_summary["budget_stopped"])
        self.assertEqual(b_summary["deferred_domains"], 1)
        self.assertEqual([r["domain"] for r in b_results], ["alpha.io"])
        # alpha.io flushed incrementally in Step 3; deferred beta.io flushed at end against existing cache.
        self.assertEqual(budget_batches, [["alpha.io"], ["beta.io"]])

        # Dynamic CreditTracker month rollover reloads counters cleanly.
        fake_db = MagicMock()
        fake_db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
        fake_db.rpc.return_value.execute.return_value.data = 1.0
        with patch.object(ce, "datetime") as dt_mock:
            dt_mock.now.return_value = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
            tr = ce.CreditTracker(db=fake_db, limits={"apollo": 2.0})
            self.assertTrue(tr.spend("apollo", 1.0))
            self.assertEqual(tr.used["apollo"], 1.0)
            dt_mock.now.return_value = datetime(2027, 1, 1, 0, 1, tzinfo=timezone.utc)
            self.assertTrue(tr.spend("apollo", 1.0))
            self.assertEqual(tr.month, "2027-01")
            self.assertEqual(tr.used["apollo"], 1.0)


class TestEnrichmentProvenanceGaps(unittest.TestCase):
    def _base_info(self, **overrides):
        info = {
            "company_name": "Acme",
            "company_website": "https://acme.io",
            "source_table": "jobs",
            "jobs_30d": 1,
            "departments": {"Engineering"},
        }
        info.update(overrides)
        return info

    def test_gap1_headcount_evidence_bounds_sources_and_cache_preservation(self):
        long_raw = "employee count " + ("x" * 240)
        free_claims = [
            {
                "source": "sec_edgar", "status": "ok", "count": 420,
                "source_url": "https://www.sec.gov/Archives/edgar/data/1/10k.htm",
                "raw_text": long_raw,
            },
            # Empty/all-null entry should be omitted; extra entries capped at 5 per source.
            {"source": "sec_edgar", "status": "ok", "count": None, "min": None, "max": None, "source_url": "", "raw_text": "  "},
            *[
                {"source": "sec_edgar", "status": "ok", "count": 420 + i, "source_url": f"https://www.sec.gov/{i}", "raw_text": f"filing {i}"}
                for i in range(1, 7)
            ],
            {"source": "open_role_floor", "status": "ok", "count": None, "min": 35, "max": 5_000_000, "source_url": None, "raw_text": "35 roles"},
        ]
        llm_extractor = MagicMock(enabled=True)
        llm_site_resp = {
            "people": [], "excluded_people": [], "headcount_claims": [420], "size_bands": [],
            "claims": [{
                "source": "llm_site", "status": "ok", "count": 420, "min": 420, "max": 420,
                "source_url": "https://acme.io/about", "raw_text": "420 people worldwide",
            }],
        }
        with patch.object(ce, "extract_with_llm", return_value=llm_site_resp):
            row = ce.enrich_company(
                "acme.io",
                self._base_info(
                    llm_headcount_evidence=[{
                        "source": "llm_jd", "status": "ok", "count": 420, "min": 420, "max": 420,
                        "source_url": "https://acme.io/jobs/1", "raw_text": "team of 420",
                    }],
                ),
                None, None, None,
                precomputed_mx=(True, None),
                precomputed_site={
                    "site_text_sample": "About Acme " * 10,
                    "free_headcount": {"claims": free_claims, "source_statuses": {"sec_edgar": "ok"}},
                },
                precomputed_wikidata={"qid": "Q99", "employee_count": 420},
                llm_extractor=llm_extractor,
            )
        ev = row["discovery"]["headcount_evidence"]
        self.assertEqual(len(ev["sec_edgar"]), 5)
        self.assertEqual(len(ev["sec_edgar"][0]["raw_text"]), 200)
        self.assertEqual(ev["sec_edgar"][0]["url"], "https://www.sec.gov/Archives/edgar/data/1/10k.htm")
        self.assertEqual(ev["open_role_floor"][0]["min"], 35)
        self.assertEqual(ev["wikidata"][0]["url"], "https://www.wikidata.org/wiki/Q99")
        self.assertEqual(ev["llm_jd"][0], {
            "count": 420, "min": None, "max": None,
            "url": "https://acme.io/jobs/1", "raw_text": "team of 420",
        })
        self.assertEqual(ev["llm_site"][0]["url"], "https://acme.io/about")

        # Cached prior headcount_evidence preserved both on exact reuse and on conflict.
        prior_ev = {"sec_edgar": [{"count": 420, "min": None, "max": None, "url": "https://www.sec.gov/10k", "raw_text": "10-K"}]}
        reused = ce.enrich_company(
            "acme.io",
            self._base_info(existing={"employee_count": 420, "headcount_source": "sec_edgar", "discovery": {"headcount_evidence": prior_ev}}),
            None, None, None,
            precomputed_mx=(True, None), precomputed_site={}, precomputed_wikidata={},
        )
        self.assertEqual(reused["discovery"]["headcount_evidence"]["sec_edgar"], prior_ev["sec_edgar"])
        conflicted = ce.enrich_company(
            "acme.io",
            self._base_info(existing={"employee_count": 420, "headcount_source": "sec_edgar", "discovery": {"headcount_evidence": prior_ev}}),
            None, None, None,
            precomputed_mx=(True, None),
            precomputed_site={"employee_count": 8, "headcount_source": "site_text", "structured_size_bands": [(1, 10)]},
            precomputed_wikidata={},
        )
        self.assertEqual(conflicted["headcount_source"], "conflict")
        self.assertEqual(conflicted["discovery"]["headcount_evidence"]["cached"], prior_ev["sec_edgar"])

        # Apollo & Snov record endpoint labels.
        apollo = MagicMock(disabled=False, last_call_attempted=True, last_call_depts=[], last_call_managers=[])
        apollo.name = "apollo"
        apollo.enrich.return_value = (150, None, [])
        row_ap = ce.enrich_company(
            "acme.io", self._base_info(), apollo, None, None,
            precomputed_mx=(True, None), precomputed_site={}, precomputed_wikidata={},
        )
        self.assertEqual(row_ap["discovery"]["headcount_evidence"]["apollo"][0]["raw_text"], "organizations/enrich")

        snov = MagicMock(disabled=False, last_call_attempted=True, last_call_depts=[], last_call_managers=[])
        snov.name = "snov"
        snov.enrich.return_value = (150, [])
        row_sn = ce.enrich_company(
            "acme.io", self._base_info(), None, None, snov,
            precomputed_mx=(True, None), precomputed_site={}, precomputed_wikidata={},
        )
        self.assertEqual(row_sn["discovery"]["headcount_evidence"]["snov"][0]["raw_text"], "v2/domain-search")

    def test_gap2_and_gap3_crawl_separates_sources_and_tracks_linkedin_source(self):
        home_html = (
            '<html><head><script type="application/ld+json">'
            '{"@type":"Organization","name":"Acme","url":"https://acme.io",'
            '"numberOfEmployees":{"@type":"QuantitativeValue","value":10},'
            '"sameAs":["https://www.linkedin.com/company/acme-jsonld"]}'
            '</script></head>'
            '<body><script id="__NEXT_DATA__" type="application/json">{}</script>'
            '<a href="https://www.linkedin.com/company/acme-html">LI</a>'
            '<p>We are a team of 15 people.</p></body></html>'
        )
        spa_res = {
            "people": [], "excluded_people": [], "emails": [], "email_sources": {},
            "company_linkedin_url": "https://www.linkedin.com/company/acme-spa",
            "headcount_claims": [12], "size_bands": [],
            "build_id": None, "cms_hints": ["nextjs"], "payload_types": ["next_data"],
        }
        with patch.object(ce, "_safe_get", side_effect=lambda s, u, **o: (u, home_html if u.rstrip("/") == "https://acme.io" else "")), \
             patch.object(ce, "is_safe_public_url", return_value=True), \
             patch.object(ce, "extract_spa_data", return_value=spa_res):
            site = ce.crawl_company_site("acme.io", "https://acme.io", company_name="Acme")
        self.assertEqual(site["structured_counts"], [10])
        self.assertEqual(site["spa_counts"], [12])
        self.assertEqual(site["text_counts"], [15])
        self.assertEqual(site["company_linkedin_source"], "jsonld")
        self.assertEqual(site["headcount_evidence"]["jsonld"][0]["url"], "https://acme.io/")
        self.assertEqual(site["headcount_evidence"]["spa"][0]["url"], "https://acme.io/")
        self.assertEqual(site["headcount_evidence"]["site_text"][0]["url"], "https://acme.io/")

        row = ce.enrich_company(
            "acme.io", self._base_info(), None, None, None,
            precomputed_mx=(True, None), precomputed_site=site, precomputed_wikidata={},
        )
        self.assertEqual(row["discovery"]["headcount_claims"], {"jsonld": [10], "spa": [12], "site_text": [15]})
        self.assertEqual(row["discovery"]["company_linkedin_source"], "jsonld")
        self.assertEqual(set(row["discovery"]["headcount_evidence"]), {"jsonld", "spa", "site_text"})

        # SPA-only count uses "spa" source, not "site_text".
        spa_only_html = '<html><body><script id="__NEXT_DATA__" type="application/json">{}</script></body></html>'
        with patch.object(ce, "_safe_get", side_effect=lambda s, u, **o: (u, spa_only_html if u.rstrip("/") == "https://acme.io" else "")), \
             patch.object(ce, "is_safe_public_url", return_value=True), \
             patch.object(ce, "extract_spa_data", return_value=spa_res):
            spa_site = ce.crawl_company_site("acme.io", "https://acme.io", company_name="Acme")
        self.assertEqual(spa_site["headcount_source"], "spa")
        self.assertEqual(spa_site["company_linkedin_source"], "spa")

        # LinkedIn fallback precedence without overwriting earlier winner.
        html_only = '<html><body><a href="https://www.linkedin.com/company/acme-html">LI</a></body></html>'
        with patch.object(ce, "_safe_get", side_effect=lambda s, u, **o: (u, html_only if u.rstrip("/") == "https://acme.io" else "")), \
             patch.object(ce, "is_safe_public_url", return_value=True):
            html_site = ce.crawl_company_site("acme.io", "https://acme.io", company_name="Acme")
        self.assertEqual(html_site["company_linkedin_source"], "site_crawl")

        for label, extra in (
            ("wikidata", {"wd": {"company_linkedin_url": "https://www.linkedin.com/company/acme-wd"}}),
            ("cached", {"existing": {"company_linkedin_url": "https://www.linkedin.com/company/acme-old"}}),
            ("web_search", {"site": {"web_discovery": {"company_linkedin_url": "https://www.linkedin.com/company/acme-web"}}}),
            ("apollo", {"apollo_li": "https://www.linkedin.com/company/acme-ap"}),
            (None, {"existing": {"company_linkedin_url": "https://not-linkedin.example/acme"}}),
        ):
            with self.subTest(label=label):
                ap = None
                if "apollo_li" in extra:
                    ap = MagicMock(disabled=False, last_call_attempted=True, last_call_depts=[], last_call_managers=[])
                    ap.name = "apollo"
                    ap.enrich.return_value = (12, extra["apollo_li"], [])
                r = ce.enrich_company(
                    "acme.io",
                    self._base_info(existing=extra.get("existing") or {}),
                    ap, None, None,
                    precomputed_mx=(True, None),
                    precomputed_site=extra.get("site") or {},
                    precomputed_wikidata=extra.get("wd") or {},
                )
                self.assertEqual(r["discovery"]["company_linkedin_source"], label)

    def test_gap4_hunter_verifies_six_free_discovery_routes(self):
        routes = ("site_name_match", "github_public", "web_search", "web_press_release", "llm_jd", "llm_site")
        for idx, route in enumerate(routes):
            with self.subTest(route=route):
                person = {"name": "Sam Founder", "title": "Founder", "email": f"sam{idx}@acme.io", "provider": route}
                self.assertEqual(ce.candidate_status(person, "acme.io", True), "unverified")
                hunter = MagicMock(disabled=False, last_call_attempted=False, last_call_depts=[], last_call_managers=[])
                hunter.name = "hunter"
                hunter.verify_email.return_value = "valid"
                hunter.enrich.return_value = []
                row = ce.enrich_company(
                    "acme.io", self._base_info(), None, hunter, None,
                    precomputed_mx=(True, None),
                    precomputed_site={"employee_count": 10, "headcount_source": "jsonld", "people": [person]},
                    precomputed_wikidata={},
                )
                hunter.verify_email.assert_called_once_with(f"sam{idx}@acme.io")
                self.assertEqual(row["discovery"]["checks"][f"sam{idx}@acme.io"], "verified")
                self.assertEqual(row["primary_email_verified"], "verified")

        # Invalid, accept_all, verified, non-target, and already-checked emails are skipped; cap=3 holds.
        hunter = MagicMock(disabled=False, last_call_attempted=False, last_call_depts=[], last_call_managers=[])
        hunter.name = "hunter"
        hunter.verify_email.return_value = "valid"
        hunter.enrich.return_value = []
        people = [
            {"name": "Bad", "title": "Founder", "email": "bad@acme.io", "provider": "github_public", "email_status": "invalid"},
            {"name": "Risky", "title": "Founder", "email": "risky@acme.io", "provider": "web_search", "email_status": "accept_all"},
            {"name": "Done", "title": "Founder", "email": "done@acme.io", "provider": "llm_jd", "email_status": "verified"},
            {"name": "Checked", "title": "Founder", "email": "checked@acme.io", "provider": "llm_site"},
            {"name": "Wrong", "title": "HR Manager", "email": "hrlead@acme.io", "provider": "site_name_match"},
            *[{"name": f"Ok {i}", "title": "Founder", "email": f"ok{i}@acme.io", "provider": "web_press_release"} for i in range(4)],
        ]
        ce.enrich_company(
            "acme.io",
            self._base_info(existing={"discovery": {"checks": {"checked@acme.io": "unknown"}}}),
            None, hunter, None,
            precomputed_mx=(True, None),
            precomputed_site={"employee_count": 10, "headcount_source": "jsonld", "people": people},
            precomputed_wikidata={},
        )
        self.assertEqual(
            [c.args[0] for c in hunter.verify_email.call_args_list],
            ["ok0@acme.io", "ok1@acme.io", "ok2@acme.io"],
        )

    def test_gap6_stale_apollo_tiny_headcount_rechecked_once(self):
        jobs = [{
            "source_table": "jobs", "job_id": 1, "company_name": "Beco",
            "company_website": "https://letsbeco.com", "title": "Brand Manager",
            "published_at": "2026-12-20", "is_synced": True,
        }]
        now = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
        stale_row = {
            "domain": "letsbeco.com", "employee_count": 1, "headcount_source": "apollo",
            "manual_override": False, "enriched_at": "2026-12-28T00:00:00+00:00",
            "discovery": {"version": 3, "paid_attempted_at": "2026-12-28T00:00:00+00:00"},
        }
        apollo = MagicMock(disabled=False)
        apollo.name = "apollo"
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "lookup_free_headcount", return_value={"claims": [], "headcount_claims": [], "size_bands": [], "source_statuses": {"wikipedia": "not_found"}}) as fhc:
            results, _, _ = ce._run_enrichment_core(
                jobs, {}, {"letsbeco.com": stale_row},
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_web_discovery=True, skip_llm=True, max_workers=1,
                apollo=apollo, now=now,
            )
        self.assertTrue(fhc.called)
        apollo.enrich.assert_not_called()
        self.assertEqual(results[0]["employee_count"], None)
        self.assertEqual(results[0]["discovery"]["free_headcount_statuses"]["wikipedia"], "not_found")

        # Already-checked apollo<=2 row does NOT loop again.
        checked_row = {
            **stale_row,
            "discovery": {**stale_row["discovery"], "free_headcount_statuses": {"wikipedia": "not_found"}},
        }
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "lookup_free_headcount") as fhc2:
            res2, _, _ = ce._run_enrichment_core(
                jobs, {}, {"letsbeco.com": checked_row},
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_web_discovery=True, skip_llm=True, max_workers=1,
                now=now,
            )
        fhc2.assert_not_called()
        self.assertEqual(res2, [])

    def test_gap7_persists_subdomain_mx_hosts_without_hunter(self):
        people = [
            {"name": "A", "title": "Founder", "email": "a@careers.acme.io", "provider": "site_crawl"},
            {"name": "B", "title": "CEO", "email": "b@careers.acme.io", "provider": "site_crawl"},
            {"name": "C", "title": "COO", "email": "c@broken.acme.io", "provider": "site_crawl"},
        ]

        def _fake_mx(host, session=None):
            if host == "careers.acme.io":
                return (True, "Google", [])
            raise RuntimeError("dns timeout")

        with patch.object(ce, "check_mx_details", side_effect=_fake_mx) as mx_mock:
            row = ce.enrich_company(
                "acme.io",
                self._base_info(job_managers=[people[0]]),
                None, None, None,
                precomputed_mx=(False, None),
                precomputed_site={"employee_count": 10, "headcount_source": "jsonld", "people": people},
                precomputed_wikidata={},
            )
        self.assertEqual([c.args[0] for c in mx_mock.call_args_list], ["careers.acme.io", "broken.acme.io"])
        self.assertEqual(row["discovery"]["mx_hosts"], {"acme.io": False, "careers.acme.io": True})


class TestPhase2AuditFixes(unittest.TestCase):
    def _info(self, **overrides):
        base = {
            "company_name": "Acme",
            "company_website": "https://acme.io",
            "source_table": "jobs",
            "jobs_30d": 1,
            "departments": {"Engineering"},
        }
        base.update(overrides)
        return base

    def test_authoritative_conflict_resilience_and_bounds_preservation(self):
        # Authoritative >=30 beats weak <30 point & weak llm_size_bands; weak stays in discovery.
        site_ent = {
            "employee_count": 12, "headcount_source": "site_text",
            "free_headcount": {
                "claims": [
                    {"source": "nordic_registry", "status": "ok", "count": 19000, "source_url": "https://allabolag.se/1", "raw_text": "19000"},
                    {"source": "open_role_floor", "status": "ok", "count": None, "min": 35, "max": 5_000_000, "raw_text": "35 roles"},
                ],
                "source_statuses": {"nordic_registry": "ok", "open_role_floor": "ok"},
            },
        }
        row = ce.enrich_company(
            "acme.io", self._info(llm_size_bands={(5, 15)}), None, None, None,
            precomputed_mx=(True, None), precomputed_site=site_ent, precomputed_wikidata={},
        )
        self.assertEqual((row["employee_count"], row["headcount_source"]), (19000, "nordic_registry"))
        self.assertEqual(row["target_role"], "hiring_manager")
        self.assertEqual(row["discovery"]["headcount_claims"]["site_text"], [12])

        # Same-side exact count vs open_role_floor sentinel becomes reported_range (no 5_000_000 inflation).
        site_floor = {
            "employee_count": 500, "headcount_source": "site_text",
            "free_headcount": {
                "claims": [{"source": "open_role_floor", "status": "ok", "count": None, "min": 800, "max": 5_000_000, "raw_text": "800 roles"}],
                "source_statuses": {"open_role_floor": "ok"},
            },
        }
        r_floor = ce.enrich_company(
            "acme.io", self._info(), None, None, None,
            precomputed_mx=(True, None), precomputed_site=site_floor, precomputed_wikidata={},
        )
        self.assertEqual(r_floor["headcount_source"], "reported_range")
        self.assertEqual((r_floor["discovery"]["employee_min"], r_floor["discovery"]["employee_max"]), (500, 800))
        self.assertEqual(r_floor["size_bucket"], "enterprise_gt300")

        # Genuine authoritative <30 vs >=30 stays conflict, preserves bounds, and blocks paid calls.
        apollo = MagicMock(disabled=False)
        site_conf = {
            "free_headcount": {
                "claims": [{"source": "companies_house", "status": "ok", "count": 12, "raw_text": "12"}],
                "source_statuses": {"companies_house": "ok"},
            },
        }
        r_conf = ce.enrich_company(
            "acme.io", self._info(), apollo, None, None,
            precomputed_mx=(True, None), precomputed_site=site_conf,
            precomputed_wikidata={"qid": "Q7", "employee_count": 200},
        )
        self.assertEqual(r_conf["headcount_source"], "conflict")
        self.assertEqual((r_conf["discovery"]["employee_min"], r_conf["discovery"]["employee_max"]), (12, 200))
        apollo.enrich.assert_not_called()

        # Apollo count outside same-side bounds yields reported_range (not conflict); crossing 30 preserves bounds.
        ap_same = MagicMock(disabled=False, last_call_attempted=True, last_call_depts=[], last_call_managers=[])
        ap_same.name = "apollo"
        ap_same.enrich.return_value = (120, None, [])
        r_ap = ce.enrich_company(
            "acme.io", self._info(), ap_same, None, None,
            precomputed_mx=(True, None),
            precomputed_site={"free_headcount": {"claims": [{"source": "open_role_floor", "status": "ok", "min": 200, "max": 5_000_000, "raw_text": "200"}]}},
            precomputed_wikidata={},
        )
        self.assertEqual(r_ap["headcount_source"], "reported_range")
        self.assertEqual((r_ap["discovery"]["employee_min"], r_ap["discovery"]["employee_max"]), (120, 200))

    def test_two_pass_hunter_verify_before_domain_search_and_inline_checks(self):
        jobs = [
            {
                "source_table": "jobs", "job_id": 1, "company_name": "Alpha",
                "company_website": "https://alpha.io", "title": "Sales Manager",
                "department": "Sales", "published_at": "2026-12-20", "is_synced": True,
            },
            {
                "source_table": "jobs", "job_id": 2, "company_name": "Beta",
                "company_website": "https://beta.io", "title": "Engineering Manager",
                "department": "Engineering", "published_at": "2026-12-20", "is_synced": True,
            },
        ]
        descs = {
            ("jobs", 2): "For questions contact Engineering Director lead@beta.io.",
        }
        existing = {
            "alpha.io": {
                "domain": "alpha.io", "employee_count": 80, "headcount_source": "jsonld",
                "enriched_at": "2026-11-01T00:00:00+00:00",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [80]}},
            },
            "beta.io": {
                "domain": "beta.io", "employee_count": 500, "headcount_source": "jsonld",
                "enriched_at": "2026-11-01T00:00:00+00:00",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [500]}},
            },
        }
        tracker = ce.CreditTracker(dry_run=True, limits={"hunter": 1.0})
        hu_sess = MagicMock()

        def _hu_get(url, params=None, **kw):
            if url.endswith("/email-verifier"):
                return _fake_resp(200, {"data": {"status": "valid"}})
            return _fake_resp(200, {"data": {"emails": [
                {"first_name": "Pat", "last_name": "Head", "position": "VP Sales",
                 "value": "pat@alpha.io", "verification": {"status": "valid"}},
                {"first_name": "Bad", "last_name": "Mail", "position": "Sales Director",
                 "value": "bad@alpha.io", "verification": {"status": "invalid"}},
            ]}})

        hu_sess.get.side_effect = _hu_get
        hunter = ce.HunterProvider("hk", tracker, session=hu_sess)
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])):
            results, _, summary = ce._run_enrichment_core(
                jobs, descs, existing,
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_web_discovery=True, skip_llm=True,
                max_workers=1, hunter=hunter, tracker=tracker,
                now=datetime(2026, 12, 30, 12, tzinfo=timezone.utc),
            )
        # Verify ran on beta.io job_lead BEFORE alpha.io could spend 1.0 cr on domain-search.
        by_dom = {r["domain"]: r for r in results}
        self.assertEqual(by_dom["beta.io"]["discovery"]["checks"], {"lead@beta.io": "verified"})
        self.assertEqual(summary["credits_by_endpoint"], {"hunter:email-verifier": 0.5})
        self.assertEqual(summary["hunter_verifications"], 1)
        self.assertIn("review_email_checks", summary)
        self.assertIn("restricted_review_emails", summary)
        self.assertIn("job_queues_expanded", summary)

        # Inline Hunter domain-search verdicts populate discovery.checks without overwriting existing.
        h_inline = MagicMock(disabled=False, last_call_attempted=True, last_call_depts=["Sales"], last_call_managers=[])
        h_inline.name = "hunter"
        h_inline.verify_email.return_value = None
        h_inline.enrich.return_value = [
            {"name": "Pat", "title": "VP Sales", "email": "pat@alpha.io", "email_status": "valid", "provider": "hunter"},
            {"name": "Bad", "title": "Sales Director", "email": "bad@alpha.io", "email_status": "invalid", "provider": "hunter"},
            {"name": "Keep", "title": "Head of Sales", "email": "keep@alpha.io", "email_status": "valid", "provider": "hunter"},
        ]
        r_inline = ce.enrich_company(
            "alpha.io",
            self._info(departments={"Sales"}, search_departments=["Sales"],
                       existing={"discovery": {"checks": {"keep@alpha.io": "invalid"}}}),
            None, h_inline, None,
            precomputed_mx=(True, None),
            precomputed_site={"employee_count": 80, "headcount_source": "jsonld"},
            precomputed_wikidata={},
        )
        self.assertEqual(r_inline["discovery"]["checks"], {
            "keep@alpha.io": "invalid", "pat@alpha.io": "verified", "bad@alpha.io": "invalid",
        })

        # Verifier uses full info["departments"] (not search_departments) and skips domain-search on unknown role.
        h_unk = MagicMock(disabled=False)
        h_unk.name = "hunter"
        ce.enrich_company(
            "unk.io", self._info(), None, h_unk, None,
            precomputed_mx=(True, None), precomputed_site={}, precomputed_wikidata={},
        )
        h_unk.enrich.assert_not_called()

        h_full = MagicMock(disabled=False, last_call_attempted=False, last_call_depts=[], last_call_managers=[])
        h_full.name = "hunter"
        h_full.verify_email.return_value = "valid"
        h_full.enrich.return_value = []
        ce.enrich_company(
            "full.io",
            self._info(departments={"Engineering", "Sales"}, search_departments=["Sales"]),
            None, h_full, None,
            precomputed_mx=(True, None),
            precomputed_site={
                "employee_count": 80, "headcount_source": "jsonld",
                "people": [{"name": "Eng Lead", "title": "Head of Engineering", "email": "eng@full.io", "provider": "site_crawl"}],
            },
            precomputed_wikidata={},
        )
        h_full.verify_email.assert_called_once_with("eng@full.io")

    def test_paid_gates_priority_apollo_retry_name_matching_and_telemetry(self):
        # Dead MX blocks Apollo, Hunter domain-search, and Snov.
        ap, hu, sn = MagicMock(disabled=False), MagicMock(disabled=False), MagicMock(disabled=False)
        ce.enrich_company(
            "dead.io", self._info(), ap, hu, sn,
            precomputed_mx=(False, None), precomputed_site={}, precomputed_wikidata={},
        )
        ap.enrich.assert_not_called()
        hu.enrich.assert_not_called()
        sn.enrich.assert_not_called()

        # Priority order places enterprise_gt300 ahead of unknown.
        ent_item = ("ent.io", {"jobs_30d": 1, "manager_names": [], "existing": {"employee_count": 500}})
        unk_item = ("unk.io", {"jobs_30d": 9, "manager_names": [], "existing": {}})
        self.assertEqual([d for d, _ in sorted([unk_item, ent_item], key=ce._domain_priority_key)], ["ent.io", "unk.io"])

        # Apollo _call leaves last_call_attempted=False on 500/422 and True on 404 (org) / 200; tracks endpoint spend.
        tracker = ce.CreditTracker(dry_run=True, limits={"apollo": 10})
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(200, {"is_logged_in": True}),
            _fake_resp(404, {}),
        ]
        sess.post.side_effect = [
            _fake_resp(500, {}),
            _fake_resp(422, {}),
            _fake_resp(404, {}),
            _fake_resp(200, {"match_confidence": "high", "person": {
                "name": "María J. García", "title": "VP Sales", "email": "maria@acme.io",
                "email_status": "verified", "organization": {"primary_domain": "acme.io"},
            }}),
        ]
        provider = ce.ApolloProvider("ak", tracker, session=sess)
        provider._call("people/match", {"name": "Maria Garcia"}, "match")
        self.assertFalse(provider.last_call_attempted)
        provider._call("people/match", {"name": "Maria Garcia"}, "match")
        self.assertFalse(provider.last_call_attempted)
        provider._call("people/match", {"name": "Maria Garcia"}, "match")
        self.assertFalse(provider.last_call_attempted)
        provider._call("organizations/enrich", {"domain": "acme.io"}, "org")
        self.assertTrue(provider.last_call_attempted)
        cand = provider._reveal("acme.io", name="Maria Garcia")
        self.assertIsNotNone(cand)
        self.assertEqual(cand["email"], "maria@acme.io")
        self.assertEqual(tracker.run_spend_detail["apollo:people/match"], 4.0)
        self.assertEqual(tracker.run_spend_detail["apollo:organizations/enrich"], 1.0)
        self.assertFalse(ce._same_person_name("John Smith", "John Doe"))
        self.assertFalse(ce._same_person_name("John Smith Jr", "John Davis Jr"))
        self.assertTrue(ce._same_person_name("John Smith Jr.", "John Smith"))
        self.assertFalse(ce._same_person_name("Mary-Jane Watson", "Mary Watson"))
        self.assertFalse(ce._same_person_name("Anna Marie Lee", "Anna Grace Lee"))
        self.assertTrue(ce._same_person_name("Anna Marie Lee", "Anna M. Lee"))

    def test_preserves_discovery_statuses_and_guards_skip_free_headcount(self):
        prior_disc = {
            "version": 3,
            "free_headcount_statuses": {"wikipedia": "ok"},
            "web_discovery_statuses": {"github": "ok"},
            "cms_hints": ["nextjs"],
            "spa_payload_types": ["next_data"],
        }
        row = ce.enrich_company(
            "wiki.io",
            self._info(existing={"employee_count": 400, "headcount_source": "wikipedia", "discovery": prior_disc}),
            None, None, None,
            precomputed_mx=(True, None), precomputed_site={}, precomputed_wikidata={},
        )
        self.assertEqual(row["discovery"]["free_headcount_statuses"], {"wikipedia": "ok"})
        self.assertEqual(row["discovery"]["web_discovery_statuses"], {"github": "ok"})
        self.assertEqual(row["discovery"]["cms_hints"], ["nextjs"])
        self.assertEqual(row["discovery"]["spa_payload_types"], ["next_data"])

        # --skip-free-headcount does NOT invalidate apollo <= 2 rows.
        jobs = [{
            "source_table": "jobs", "job_id": 1, "company_name": "Beco",
            "company_website": "https://letsbeco.com", "title": "Brand Manager",
            "published_at": "2026-12-20", "is_synced": True,
        }]
        stale_row = {
            "domain": "letsbeco.com", "employee_count": 1, "headcount_source": "apollo",
            "manual_override": False, "enriched_at": "2026-12-28T00:00:00+00:00",
            "discovery": {"version": 3, "paid_attempted_at": "2026-12-28T00:00:00+00:00"},
        }
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])):
            res, _, _ = ce._run_enrichment_core(
                jobs, {}, {"letsbeco.com": stale_row},
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_web_discovery=True, skip_llm=True, max_workers=1,
                now=datetime(2026, 12, 29, 12, tzinfo=timezone.utc),
            )
        self.assertEqual(res, [])

    def test_subdomain_mx_used_by_has_direct_and_prepare_domain(self):
        # _has_direct honors subdomain mx_hosts (zero paid calls).
        ap = MagicMock(disabled=False)
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])):
            row = ce.enrich_company(
                "acme.io",
                self._info(), ap, None, None,
                precomputed_mx=(None, None),
                precomputed_site={
                    "employee_count": 10, "headcount_source": "jsonld",
                    "people": [{"name": "Sam", "title": "Founder", "email": "sam@careers.acme.io", "provider": "site_crawl"}],
                },
                precomputed_wikidata={},
            )
        ap.enrich.assert_not_called()
        self.assertEqual(row["discovery"]["mx_hosts"], {"careers.acme.io": True})

        # _prepare_domain honors discovery.mx_hosts when computing covered departments.
        info = self._info(
            departments={"Engineering"},
            openings=[({"department": "Engineering"}, {"candidates": []})],
        )
        ce._prepare_domain(info, {
            "domain": "acme.io", "mx_valid": False,
            "primary_name": "Eng Head", "primary_title": "Head of Engineering",
            "primary_email": "eng@careers.acme.io", "primary_email_verified": "mx_valid",
            "discovery": {"mx_hosts": {"careers.acme.io": True}},
        })
        self.assertEqual(info["search_departments"], [])

    def test_phase4_weak_site_bands_step3a_flush_and_restricted_propagation(self):
        # Prose/unsplit site_bands=(1,20) + weak jd=12 + weak llm_jd=(1,15) + weak prose 50
        # never veto or widen authoritative nordic_registry=19000 + open_role_floor=(30, 5M).
        site_3a = {
            "employee_count": 12, "headcount_source": "site_text",
            "size_bands": [(1, 20)],
            "free_headcount": {
                "claims": [
                    {"source": "nordic_registry", "status": "ok", "count": 19000, "raw_text": "19000"},
                    {"source": "open_role_floor", "status": "ok", "min": 30, "max": 5_000_000, "raw_text": "30"},
                ],
            },
        }
        r_3a = ce.enrich_company(
            "ent.io",
            self._info(job_description={12, 50}, listing_bands={(1, 15)}),
            None, None, None,
            precomputed_mx=(True, None), precomputed_site=site_3a, precomputed_wikidata={},
        )
        self.assertEqual((r_3a["employee_count"], r_3a["headcount_source"]), (19000, "nordic_registry"))
        self.assertEqual((r_3a["size_bucket"], r_3a["target_role"]), ("enterprise_gt300", "hiring_manager"))

        # crawl_company_site keeps jsonld structured_size_bands separate from prose weak_site_bands.
        html = (
            '<html><head><script type="application/ld+json">'
            '{"@type":"Organization","name":"Acme","url":"https://acme.io",'
            '"numberOfEmployees":{"@type":"QuantitativeValue","minValue":50,"maxValue":200}}'
            '</script></head><body><p>Company size: 10-20 employees.</p></body></html>'
        )
        with patch.object(ce, "_safe_get", side_effect=lambda s, u, **o: (u, html if u.rstrip("/") == "https://acme.io" else "")), \
             patch.object(ce, "is_safe_public_url", return_value=True):
            crawled = ce.crawl_company_site("acme.io", "https://acme.io", company_name="Acme")
        self.assertEqual(crawled["structured_size_bands"], [(50, 200)])
        self.assertEqual(crawled["weak_site_bands"], [(10, 20)])

        # Step 3b persists ctx rows that gained paid Hunter verdicts in Step 3a even after run_deadline.
        clock = _FakeClock(start=100.0)
        saved_domains = []
        jobs = [{
            "source_table": "jobs", "job_id": 1, "company_name": "Beta",
            "company_website": "https://beta.io", "title": "Engineering Manager",
            "department": "Engineering", "published_at": "2026-12-20", "is_synced": True,
        }]
        descs = {("jobs", 1): "Contact Engineering Director lead@beta.io."}
        existing = {
            "beta.io": {
                "domain": "beta.io", "employee_count": 500, "headcount_source": "jsonld",
                "enriched_at": "2026-11-01T00:00:00+00:00",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [500]}},
            },
        }
        tracker = ce.CreditTracker(dry_run=True, limits={"hunter": 2.0})
        hu_sess = MagicMock()

        def _hu_timeout(url, **kw):
            clock.advance(20.0)
            return _fake_resp(200, {"data": {"status": "valid"}})

        hu_sess.get.side_effect = _hu_timeout
        hunter = ce.HunterProvider("hk", tracker, session=hu_sess)
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])), \
             patch.object(ce.time, "monotonic", side_effect=clock), \
             patch.object(ce, "_save_company", side_effect=lambda _d, r, _e: (saved_domains.append(r["domain"]), {**r, "updated_at": "2026-12-30T12:00:00+00:00"})[1]), \
             patch.object(ce, "_save_jobs", return_value=(1, 0)):
            res_t, _, sum_t = ce._run_enrichment_core(
                jobs, descs, existing,
                dry_run=False, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_web_discovery=True, skip_llm=True,
                max_workers=1, runtime_budget_sec=10.0, hunter=hunter, tracker=tracker, db=MagicMock(),
                now=datetime(2026, 12, 30, 12, tzinfo=timezone.utc),
            )
        self.assertTrue(sum_t["budget_stopped"])
        self.assertEqual(saved_domains, ["beta.io"])
        self.assertEqual(res_t[0]["discovery"]["checks"], {"lead@beta.io": "verified"})
        self.assertEqual(sum_t["restricted_review_emails"], 0)

        # Propagated recipient_restricted counts toward restricted_review_emails.
        r_jobs = [
            {
                "source_table": "jobs", "job_id": 1, "company_name": "Acme",
                "company_website": "https://acme.io", "title": "Sales Manager",
                "department": "Sales", "published_at": "2026-12-20", "is_synced": True,
            },
            {
                "source_table": "jobs", "job_id": 2, "company_name": "Acme",
                "company_website": "https://acme.io", "title": "Sales Lead",
                "department": "Sales", "published_at": "2026-12-20", "is_synced": True,
            },
        ]
        r_descs = {("jobs", 1): "No recruitment agencies. Contact VP Sales pat@acme.io."}
        r_ex = {
            "acme.io": {
                "domain": "acme.io", "employee_count": 500, "headcount_source": "jsonld",
                "mx_valid": True, "enriched_at": "2026-12-29T00:00:00+00:00",
                "primary_name": "Pat", "primary_title": "VP Sales",
                "primary_email": "pat@acme.io", "primary_email_verified": "verified",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [500]}},
            },
        }
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])):
            _, _, r_sum = ce._run_enrichment_core(
                r_jobs, r_descs, r_ex,
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_web_discovery=True, skip_llm=True, max_workers=1,
                now=datetime(2026, 12, 30, 12, tzinfo=timezone.utc),
            )
        self.assertEqual(r_sum["restricted_review_emails"], 1)


class TestPhase5BudgetAndFunnels(unittest.TestCase):
    def test_llm_priority_prevents_starvation_lifts_ambiguous_jd_and_strict_triggers(self):
        # 100 JDs on big.io (known size, bare "contact employees" shouldn't trigger LLM)
        # must NOT starve llm_site on nosize.io or ambiguous Job contact/job_lead emails.
        jobs = [
            {
                "source_table": "jobs", "job_id": i, "company_name": "BigCo",
                "company_website": "https://big.io", "title": f"Engineer {i}",
                "department": "Engineering", "published_at": "2026-12-20", "is_synced": True,
            }
            for i in range(1, 101)
        ] + [
            {
                "source_table": "jobs", "job_id": 201, "company_name": "NoSize",
                "company_website": "https://nosize.io", "title": "Account Executive",
                "department": "Sales", "published_at": "2026-12-20", "is_synced": True,
            },
            {
                "source_table": "jobs", "job_id": 202, "company_name": "AmbCo",
                "company_website": "https://amb.io", "title": "Specialist",
                "department": "", "published_at": "2026-12-20", "is_synced": True,
            },
            {
                "source_table": "jobs", "job_id": 203, "company_name": "AmbCo",
                "company_website": "https://amb.io", "title": "Data Analyst",
                "department": "Data", "published_at": "2026-12-20", "is_synced": True,
            },
        ]
        descs = {
            **{("jobs", i): "Please contact our 500 employees to apply." for i in range(1, 101)},
            ("jobs", 201): "Great role in Sales.",
            # Ambiguous published JD email (same email duplicated across 2 listings -> 1 call).
            ("jobs", 202): "Questions? Reach Anna at anna@amb.io.",
            ("jobs", 203): "Questions? Reach Anna at anna@amb.io.",
        }
        existing = {
            "big.io": {
                "domain": "big.io", "employee_count": 500, "headcount_source": "jsonld",
                "enriched_at": "2026-11-01T00:00:00+00:00",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [500]}},
            },
            "amb.io": {
                "domain": "amb.io", "employee_count": 120, "headcount_source": "jsonld",
                "enriched_at": "2026-11-01T00:00:00+00:00",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [120]}},
            },
        }
        llm_calls = []

        def _fake_llm(text, *, kind, domain, **kw):
            llm_calls.append((kind, domain))
            if kind == "site":
                return {"people": [], "excluded_people": [], "headcount_claims": [45], "size_bands": [], "claims": []}
            return {
                "people": [{"name": "Anna Berg", "title": "Hiring Manager", "email": "anna@amb.io", "provider": "llm_jd"}],
                "excluded_people": [], "headcount_claims": [], "size_bands": [], "claims": [],
                "department_hint": "Sustainability" if domain == "amb.io" else None,
            }

        fake_client = MagicMock(enabled=True)
        fake_client.budget.can_call.return_value = True
        fake_client.budget.calls_made = 2
        fake_client.status_counts = {"site:openai/gpt-oss-20b:ok": 1, "jd:openai/gpt-oss-20b:ok": 1}

        def _fake_crawl(dom, *_a, **_kw):
            return {
                "emails": [], "company_linkedin_url": None, "people": [],
                "site_text_sample": "About NoSize: we are a team of 45 specialists building tools." if dom == "nosize.io" else "",
            }

        hunter = MagicMock(disabled=False)
        hunter.name = "hunter"
        hunter.verify_email.return_value = "valid"
        hunter.enrich.return_value = []
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])), \
             patch.object(ce, "crawl_company_site", side_effect=_fake_crawl), \
             patch.object(ce, "extract_with_llm", side_effect=_fake_llm):
            results, jd_rows_out, summary = ce._run_enrichment_core(
                jobs, descs, existing,
                dry_run=True, skip_wikidata=True, skip_free_headcount=True,
                skip_web_discovery=True, llm_extractor=fake_client, hunter=hunter, max_workers=1,
                now=datetime(2026, 12, 31, 12, tzinfo=timezone.utc),
            )
        # Priority 1: llm_site ran on nosize.io; Priority 2: llm_jd ran ONCE on amb.io (deduped);
        # bare "contact"/"employees" on 100 big.io JDs triggered ZERO calls.
        self.assertEqual(llm_calls, [("site", "nosize.io"), ("jd", "amb.io")])
        by_dom = {r["domain"]: r for r in results}
        self.assertEqual(by_dom["nosize.io"]["headcount_source"], "llm_site")
        # Upgraded llm_jd Hiring Manager overrides demoted Job contact for same email (and verifies via Hunter in 3a).
        amb_jd = next(r for r in jd_rows_out if r["job_id"] == 202)
        self.assertEqual(amb_jd["outreach"]["match_status"], "matched")
        self.assertEqual(amb_jd["outreach"]["primary_email"], "anna@amb.io")
        # department_hint propagates into company discovery.departments.
        self.assertIn("Sustainability", by_dom["amb.io"]["discovery"]["departments"])
        self.assertEqual(summary["llm_status"], {"site:openai/gpt-oss-20b:ok": 1, "jd:openai/gpt-oss-20b:ok": 1})

        # enrich_company forwards precomputed_llm_site without calling extract_with_llm again.
        with patch.object(ce, "extract_with_llm") as llm_spy:
            ce.enrich_company(
                "nosize.io",
                {
                    "company_name": "NoSize", "company_website": "https://nosize.io",
                    "source_table": "jobs", "jobs_30d": 1, "departments": set(),
                },
                None, None, None,
                precomputed_mx=(True, None),
                precomputed_site={"site_text_sample": "About us " * 10},
                precomputed_wikidata={},
                llm_extractor=fake_client,
                precomputed_llm_site={},
            )
        llm_spy.assert_not_called()

    def test_zero_pii_funnels_and_llm_status_counts(self):
        import llm_extract as le

        # Real GroqExtractor records kind:model:status with zero PII.
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock(finish_reason="stop", message=MagicMock(content='{"people":[],"headcount_claims":[],"size_bands":[],"department_hint":null}'))]
        mock_client.chat.completions.create.return_value = mock_resp
        ext = le.build_extractor(client=mock_client, max_calls=5, models=("openai/gpt-oss-20b",))
        ext.extract("Hiring manager Alice Smith alice@acme.io", kind="jd", domain="acme.io")
        ext.extract("Hiring manager Alice Smith alice@acme.io", kind="jd", domain="acme.io")
        self.assertEqual(ext.status_counts["jd:openai/gpt-oss-20b:ok"], 1)
        self.assertEqual(ext.status_counts["jd:cache:cached"], 1)
        for key in ext.status_counts:
            self.assertNotIn("@", key)
            self.assertNotIn("acme.io", key)

        jobs = [
            {
                "source_table": "jobs", "job_id": 1, "company_name": "Alpha",
                "company_website": "https://alpha.io", "title": "Sales Manager",
                "department": "Sales", "published_at": "2026-12-20", "is_synced": True,
            },
            {
                "source_table": "jobs", "job_id": 2, "company_name": "Beta",
                "company_website": "https://beta.io", "title": "Ops Manager",
                "department": "Operations", "published_at": "2026-12-20", "is_synced": True,
            },
            {
                "source_table": "jobs", "job_id": 3, "company_name": "Gamma",
                "company_website": "https://gamma.io", "title": "Sales Rep",
                "department": "Sales", "published_at": "2026-12-20", "is_synced": True,
            },
        ]
        descs = {
            ("jobs", 1): "No recruitment agencies. Hiring Manager: Bob b@alpha.io.",
            ("jobs", 2): "Hiring Manager: Sue s@beta.io.",
            ("jobs", 3): "Join our growing team.",
        }
        existing = {
            "alpha.io": {
                "domain": "alpha.io", "employee_count": 80, "headcount_source": "jsonld",
                "enriched_at": "2026-11-01T00:00:00+00:00",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [80]}},
            },
        }
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])), \
             patch.object(ce, "lookup_free_headcount", return_value={
                 "claims": [], "headcount_claims": [], "size_bands": [],
                 "source_statuses": {"wikipedia": "not_found"},
             }), \
             patch.object(ce, "discover_web_contacts", return_value={
                 "people": [], "emails": [], "excluded_people": [], "excluded_emails": [],
                 "company_linkedin_url": None, "email_sources": {}, "statuses": {"github": "rate_limited"},
             }):
            _, _, summary = ce._run_enrichment_core(
                jobs, descs, existing,
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_llm=True, max_workers=1,
                now=datetime(2026, 12, 31, 12, tzinfo=timezone.utc),
            )
        self.assertEqual(sum(summary["jd_email_funnel"].values()), summary["jd_direct_emails"])
        self.assertEqual(summary["jd_email_funnel"]["restricted"], 1)
        self.assertEqual(summary["jd_email_funnel"]["missing_headcount"], 1)
        self.assertEqual(sum(summary["headcount_miss_reasons"].values()), summary["headcount_sources"].get("none", 0))
        self.assertEqual(summary["headcount_miss_reasons"]["free_hc_not_found"], 2)
        self.assertEqual(summary["free_headcount_statuses"]["wikipedia:not_found"], 2)
        self.assertEqual(summary["web_discovery_statuses"]["github:rate_limited"], 1)
        for field in ("jd_email_funnel", "headcount_miss_reasons", "free_headcount_statuses", "web_discovery_statuses", "llm_status"):
            for k in summary[field]:
                self.assertNotIn("@", k)
                self.assertNotIn("alpha.io", k)
                self.assertNotIn("beta.io", k)
                self.assertNotIn("gamma.io", k)

        # jd_email_funnel does NOT count a demoted contact_email as matched_* when a different person won.
        m_jobs = [{
            "source_table": "jobs", "job_id": 1, "company_name": "Alpha",
            "company_website": "https://alpha.io", "title": "Sales Manager",
            "department": "Sales", "published_at": "2026-12-20", "is_synced": True,
        }]
        m_descs = {("jobs", 1): "Questions? Reach other@alpha.io."}
        m_ex = {
            "alpha.io": {
                "domain": "alpha.io", "employee_count": 80, "headcount_source": "jsonld",
                "mx_valid": True, "enriched_at": "2026-12-29T00:00:00+00:00",
                "primary_name": "Pat Winner", "primary_title": "VP Sales",
                "primary_email": "winner@alpha.io", "primary_email_verified": "verified",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [80]}},
            },
        }
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])):
            _, _, m_sum = ce._run_enrichment_core(
                m_jobs, m_descs, m_ex,
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_web_discovery=True, skip_llm=True, max_workers=1,
                now=datetime(2026, 12, 31, 12, tzinfo=timezone.utc),
            )
        self.assertEqual(m_sum["jd_email_funnel"].get("matched_verified", 0), 0)
        self.assertEqual(sum(m_sum["jd_email_funnel"].values()), m_sum["jd_direct_emails"])

    def test_apollo_max_org_enrich_caps_unknown_without_disabling_people_match(self):
        tracker = ce.CreditTracker(dry_run=True, limits={"apollo": 10})
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(200, {"is_logged_in": True}),
            _fake_resp(200, {"organization": {}}),
            _fake_resp(200, {"organization": {}}),
        ]
        sess.post.side_effect = [
            _fake_resp(200, {"people": [{"id": "p1", "title": "VP Sales", "has_email": True, "organization": {"primary_domain": "known.io"}}]}),
            _fake_resp(200, {"match_confidence": "high", "person": {
                "id": "p1", "name": "Jane Doe", "title": "VP Sales", "email": "jane@known.io",
                "email_status": "verified", "organization": {"primary_domain": "known.io"},
            }}),
        ]
        ap = ce.ApolloProvider("ak", tracker, session=sess, max_org_enrich=2)
        self.assertEqual(ap.enrich("u1.io", "unknown"), (None, None, []))
        self.assertEqual(ap.enrich("u2.io", "unknown"), (None, None, []))
        # 3rd unknown domain hits cap without disabling Apollo.
        self.assertEqual(ap.enrich("u3.io", "unknown"), (None, None, []))
        self.assertFalse(ap.disabled)
        self.assertEqual(tracker.last_status["apollo"], "org_enrich_capped")
        self.assertEqual(tracker.run_spend_detail["apollo:organizations/enrich"], 2.0)
        # Known-size domain still runs people/match!
        _, _, found = ap.enrich("known.io", "hiring_manager", departments=["Sales"])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["email"], "jane@known.io")
        self.assertEqual(tracker.run_spend_detail["apollo:people/match"], 1.0)
        # 0 disables organizations/enrich; negative raises ValueError.
        ap0 = ce.ApolloProvider("ak", ce.CreditTracker(dry_run=True, limits={"apollo": 5}), session=MagicMock(), max_org_enrich=0)
        ap0._health_checked = True
        self.assertEqual(ap0.enrich("u4.io", "unknown"), (None, None, []))
        ap0.session.get.assert_not_called()
        with self.assertRaises(ValueError):
            ce.ApolloProvider("ak", tracker, max_org_enrich=-1)
        # Spend refusal does NOT consume _org_enrich_calls.
        empty_tr = ce.CreditTracker(dry_run=True, limits={"apollo": 0})
        ap_empty = ce.ApolloProvider("ak", empty_tr, session=MagicMock(), max_org_enrich=1)
        ap_empty._health_checked = True
        ap_empty._call("organizations/enrich", {"domain": "nope.io"}, "org")
        self.assertEqual(ap_empty._org_enrich_calls, 0)

        # Re-linking after llm_jd does NOT duplicate jd_named_manager candidates.
        relink_jobs = [
            {"source_table": "jobs", "job_id": 1, "company_name": "RL", "company_website": "https://rl.io", "title": "Eng Lead", "published_at": "2026-12-20", "is_synced": True},
            {"source_table": "jobs", "job_id": 2, "company_name": "RL", "company_website": "https://rl.io", "title": "Eng Manager", "published_at": "2026-12-20", "is_synced": True},
        ]
        relink_descs = {
            ("jobs", 1): "Report to Jane Roe.",
            ("jobs", 2): "Contact Jane Roe at jane.roe@rl.io.",
        }
        relink_ex = {
            "rl.io": {
                "domain": "rl.io", "employee_count": 100, "headcount_source": "jsonld",
                "enriched_at": "2026-11-01T00:00:00+00:00",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [100]}},
            },
        }
        rl_llm = MagicMock(enabled=True)
        rl_llm.budget.can_call.return_value = True
        rl_llm.budget.calls_made = 1
        rl_llm.status_counts = {}
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])), \
             patch.object(ce, "extract_with_llm", return_value={"people": [], "excluded_people": [], "headcount_claims": [], "size_bands": [], "claims": [], "department_hint": "Engineering"}):
            _, rl_jds, _ = ce._run_enrichment_core(
                relink_jobs, relink_descs, relink_ex,
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_web_discovery=True, llm_extractor=rl_llm, max_workers=1,
                now=datetime(2026, 12, 31, 12, tzinfo=timezone.utc),
            )
        self.assertEqual(len(rl_jds[0]["outreach"].get("additional_contacts") or ()), 0)


class TestHillclimbFixes(unittest.TestCase):
    def test_fetch_free_signals_respects_country_filters_and_sec_negative_cache(self):
        seen_calls = []

        def _fake_lookup(domain, company_name="", **kw):
            seen_calls.append((domain, kw.get("sources"), kw.get("respect_country_filters")))
            if "sec_edgar" in (kw.get("sources") or ()):
                kw["sec_tickers_cache"]["error"] = ("blocked", "http_403")
                return {"claims": [], "headcount_claims": [], "size_bands": [], "source_statuses": {"sec_edgar": "blocked"}}
            return {"claims": [], "headcount_claims": [], "size_bands": [], "source_statuses": {"wikipedia": "not_found"}}

        info = {
            "company_name": "Acme India",
            "company_website": "https://acme.in",
            "departments": {"Engineering"},
            "job_titles": ["Engineer"],
            "openings": [({"location": "Bengaluru, IN"}, {})],
            "existing": {},
        }
        sec_cache = {}
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "lookup_free_headcount", side_effect=_fake_lookup):
            ce._fetch_free_signals(
                "acme.in", info, skip_site_crawl=True, skip_wikidata=True,
                skip_web_discovery=True, sec_tickers_cache=sec_cache, sec_cache_lock=ce.threading.Lock(),
            )
        self.assertTrue(all(flag is True for _, _, flag in seen_calls))
        self.assertIn("error", sec_cache)

    def test_enrich_verify_prioritizes_job_managers_and_leads_over_weak_candidates(self):
        hunter = MagicMock(disabled=False)
        hunter.name = "hunter"
        hunter.tracker = None
        hunter.verify_email.return_value = "valid"
        ctx = {
            "domain": "acme.io",
            "checks": {},
            "email_host_mx_cache": {"acme.io": True},
            "target_role": "hiring_manager",
            "all_depts": ["Engineering"],
            "job_managers": [{"name": "Mgr One", "title": "Engineering Manager", "email": "mgr@acme.io", "provider": "jd_named_manager"}],
            "job_leads": [{"name": "Lead One", "title": "Lead (job listing)", "email": "lead@acme.io", "provider": "jd_direct"}],
            "candidates": [
                {"name": "Web One", "title": "Head of Engineering", "email": "web@acme.io", "provider": "web_search"},
                {"name": "Name Match", "title": "Director of Engineering", "email": "nm@acme.io", "provider": "site_name_match"},
                {"name": "Apollo One", "title": "VP Engineering", "email": "ap@acme.io", "provider": "apollo"},
            ],
            "site_people": [{"name": "Site One", "title": "Engineering Director", "email": "site@acme.io", "provider": "site_crawl"}],
        }
        ce._enrich_verify(ctx, hunter)
        self.assertEqual(
            [c.args[0] for c in hunter.verify_email.call_args_list],
            ["mgr@acme.io", "lead@acme.io", "ap@acme.io"],
        )

    def test_web_only_refresh_search_gaps_resolved_headcount_and_founder_skip(self):
        # Cross-30 band and conflict are NOT resolved headcounts.
        self.assertFalse(ce._is_domain_headcount_resolved(
            {"existing": {}}, {"size_bands": [(11, 50)]}, {},
        ))
        self.assertFalse(ce._is_domain_headcount_resolved(
            {"existing": {}}, {"headcount_claims": [15, 200]}, {},
        ))
        self.assertTrue(ce._is_domain_headcount_resolved(
            {"existing": {}}, {"headcount_claims": [150]}, {},
        ))

        # web_only_refresh makes 0 crawl, wikidata, free_hc, and llm_site calls.
        job = {
            "source_table": "jobs", "job_id": 1, "company_name": "Northgrid",
            "company_website": "https://northgrid.io", "title": "Engineer",
            "department": "Engineering", "location": "Stockholm, Sweden",
            "published_at": "2026-12-20", "is_synced": True,
        }
        info = {
            "company_name": "Northgrid", "company_website": "https://northgrid.io",
            "departments": {"Engineering"}, "search_departments": ["Engineering"],
            "job_titles": ["Engineer"], "openings": [(job, {})],
            "existing": {"domain": "northgrid.io", "employee_count": 200, "mx_valid": True, "source_provider": "site_crawl"},
            "rediscover": True, "web_only_refresh": True, "search_gaps": [(job, {})], "uncovered_dept_gaps": [],
        }
        with patch.object(ce, "crawl_company_site") as m_crawl, \
             patch.object(ce, "fetch_wikidata_company") as m_wd, \
             patch.object(ce, "lookup_free_headcount") as m_fh, \
             patch.object(ce, "discover_web_contacts", return_value={"queries_run": [], "people": [], "emails": [], "statuses": {}}) as m_web, \
             patch.object(ce, "search_plan", return_value=["q1"]) as m_plan:
            ce._fetch_free_signals("northgrid.io", info)
        m_crawl.assert_not_called()
        m_wd.assert_not_called()
        m_fh.assert_not_called()
        m_web.assert_called_once()
        self.assertEqual(m_plan.call_args.args[2], 200)

        # Covered >=30 company (verified dept lead lacks literal city) skips normal-run search
        # but stays in search_gaps for rediscovery rotation; freshly resolved headcount feeds search_plan.
        covered_info = {
            "company_name": "Northgrid", "company_website": "https://northgrid.io",
            "departments": {"Engineering"}, "job_titles": ["Engineer"],
            "openings": [(job, {})],
        }
        existing_cov = {
            "domain": "northgrid.io", "employee_count": 500, "mx_valid": True,
            "primary_name": "Alice Roe", "primary_title": "Head of Engineering",
            "primary_email": "alice@northgrid.io", "primary_email_verified": "verified",
            "source_provider": "site_crawl",
        }
        ce._prepare_domain(covered_info, existing_cov)
        self.assertEqual(covered_info["uncovered_dept_gaps"], [])
        self.assertEqual(len(covered_info["search_gaps"]), 1)
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "discover_web_contacts") as m_web2:
            ce._fetch_free_signals(
                "northgrid.io", covered_info,
                skip_site_crawl=True, skip_wikidata=True, skip_free_headcount=True,
            )
        m_web2.assert_not_called()

        # Freshly resolved headcount from Wikidata passes into search_plan (not stale None).
        uncov_info = {
            "company_name": "NewCo", "company_website": "https://newco.io",
            "departments": {"Engineering"}, "job_titles": ["Engineer"],
            "openings": [(job, {})],
        }
        ce._prepare_domain(uncov_info, {"domain": "newco.io", "employee_count": None})
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "fetch_wikidata_company", return_value={"employee_count": 1200, "people": []}), \
             patch.object(ce, "search_plan", return_value=["q1"]) as m_plan2, \
             patch.object(ce, "discover_web_contacts", return_value={"queries_run": [], "people": [], "emails": [], "statuses": {}}):
            ce._fetch_free_signals(
                "newco.io", uncov_info,
                skip_site_crawl=True, skip_free_headcount=True,
            )
        self.assertEqual(m_plan2.call_args.args[2], 1200)

        # rediscover=True skips <30 company with a verified founder.
        founder_info = {"openings": [(job, {})], "search_gaps": [(job, {})], "blocked_emails": set()}
        founder_info["existing"] = {
            "domain": "tiny.io", "employee_count": 12, "mx_valid": True,
            "primary_name": "Sam Founder", "primary_title": "Founder",
            "primary_email": "sam@tiny.io", "primary_email_verified": "verified",
            "source_provider": "site_crawl",
        }
        self.assertEqual(ce._gap_domains({"tiny.io": founder_info}), [])

    def test_ddg_two_timeout_circuit_breaker_persists_across_domains(self):
        web_state = {"blocked_providers": set()}
        web_lock = ce.threading.Lock()
        timeout_hits = 0

        def _fake_discover(dom, *_a, state=None, **_kw):
            nonlocal timeout_hits
            if "ddg" in state.setdefault("blocked_providers", set()):
                return {"queries_run": [], "people": [], "emails": [], "statuses": {"ddg": "blocked"}}
            timeout_hits += 1
            t = state.setdefault("timeouts", {})
            t["ddg"] = t.get("ddg", 0) + 1
            if t["ddg"] >= 2:
                state["blocked_providers"].add("ddg")
            return {"queries_run": [], "people": [], "emails": [], "statuses": {"ddg": "timeout"}}

        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "discover_web_contacts", side_effect=_fake_discover):
            for idx in range(3):
                info = {
                    "company_name": f"Co{idx}", "company_website": f"https://co{idx}.io",
                    "departments": {"Sales"}, "job_titles": ["AE"], "openings": [], "existing": {},
                }
                ce._fetch_free_signals(
                    f"co{idx}.io", info,
                    skip_site_crawl=True, skip_wikidata=True, skip_free_headcount=True,
                    web_state=web_state, web_lock=web_lock,
                )
        self.assertEqual(timeout_hits, 2)
        self.assertEqual(web_state["timeouts"]["ddg"], 2)
        self.assertIn("ddg", web_state["blocked_providers"])

    def test_step25_sub_deadline_preserves_step3b_and_skips_llm_site_on_web_only_refresh(self):
        jobs = [
            {
                "source_table": "jobs", "job_id": 1, "company_name": "WebRef",
                "company_website": "https://webref.io", "title": "Engineer",
                "department": "Engineering", "location": "Stockholm, Sweden",
                "published_at": "2026-12-20", "is_synced": True,
            },
            {
                "source_table": "jobs", "job_id": 2, "company_name": "SlowLLM",
                "company_website": "https://slowllm.io", "title": "Engineer",
                "department": "Engineering", "location": "Stockholm, Sweden",
                "published_at": "2026-12-20", "is_synced": True,
            },
        ]
        descs = {
            ("jobs", 1): "Report to Hiring Manager.",
            ("jobs", 2): "Report to Hiring Manager.",
        }
        now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        existing = {
            "webref.io": {
                "domain": "webref.io", "employee_count": 200, "mx_valid": True,
                "source_provider": "site_crawl", "enriched_at": now.isoformat(),
                "primary_name": "Alice Roe", "primary_title": "Head of Engineering",
                "primary_email": "alice@webref.io", "primary_email_verified": "verified",
                "discovery": {
                    "version": 3, "site_search_version": 1, "search_cursor": 0,
                    "departments": ["Engineering"],
                    "rediscovered_at": "2026-01-01T00:00:00+00:00",
                },
            },
        }
        llm_calls = []

        def _fake_llm(*_a, kind, domain, **_kw):
            llm_calls.append((kind, domain))
            return {"people": [], "excluded_people": [], "headcount_claims": [], "size_bands": [], "claims": []}

        fake_client = MagicMock(enabled=True)
        fake_client.budget.can_call.return_value = True
        fake_client.budget.calls_made = 0
        fake_client.status_counts = {}

        class _DummyUsage:
            attempts = {}
            errors = ()

            def reserve(self, *_a, **_kw):
                return False

        crawl_calls = []

        def _fake_crawl(dom, *_a, **_kw):
            crawl_calls.append(dom)
            return {"emails": [], "people": [], "site_text_sample": "About us " * 10}

        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "crawl_company_site", side_effect=_fake_crawl), \
             patch.object(ce, "discover_web_contacts", return_value={"queries_run": [], "people": [], "emails": [], "statuses": {}}), \
             patch.object(ce, "extract_with_llm", side_effect=_fake_llm):
            rows, _, summary = ce._run_enrichment_core(
                jobs, descs, existing,
                dry_run=False, skip_wikidata=True, skip_free_headcount=True,
                llm_extractor=fake_client, usage=_DummyUsage(), max_workers=1,
                runtime_budget_sec=0.0, now=now,
            )
        # webref.io ran strictly as web_only_refresh: 0 crawl and 0 llm_site calls.
        self.assertEqual(crawl_calls, ["slowllm.io"])
        self.assertFalse(any(d == "webref.io" and k == "site" for k, d in llm_calls))
        # Test explicit sub-deadline stops Step 2.5 before exhausting run_deadline.
        self.assertEqual(summary["companies_processed"], 2)
        self.assertFalse(summary["budget_stopped"])
        self.assertEqual({r["domain"] for r in rows}, {"webref.io", "slowllm.io"})

        # Verify LLM_STEP_BUDGET_SEC stops Step 2.5 while Step 3b still finishes cleanly.
        llm_calls.clear()
        with patch.object(ce, "LLM_STEP_BUDGET_SEC", 0.0), \
             patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "crawl_company_site", return_value={"emails": [], "people": [], "site_text_sample": "About us " * 10}), \
             patch.object(ce, "discover_web_contacts", return_value={"queries_run": [], "people": [], "emails": [], "statuses": {}}), \
             patch.object(ce, "extract_with_llm", side_effect=_fake_llm):
            rows2, _, summary2 = ce._run_enrichment_core(
                jobs, descs, existing,
                dry_run=True, skip_wikidata=True, skip_free_headcount=True,
                llm_extractor=fake_client, max_workers=1, now=now,
            )
        self.assertEqual(llm_calls, [])
        self.assertEqual([r["domain"] for r in rows2], ["slowllm.io"])
        self.assertFalse(summary2["budget_stopped"])

    def test_load_robots_retries_503_once_and_never_retries_403(self):
        sess_503 = MagicMock()
        sess_503.get.side_effect = [
            _fake_resp(503, text=""),
            _fake_resp(200, text="User-agent: *\nAllow: /\n", headers={"Content-Type": "text/plain"}),
        ]
        with patch.object(ce, "is_safe_public_url", return_value=True):
            rp = ce._load_robots("https://retry.example", sess_503)
        self.assertEqual(sess_503.get.call_count, 2)
        self.assertTrue(rp.can_fetch(ce.USER_AGENT, "https://retry.example/about"))

        for code in (401, 403, 429):
            with self.subTest(code=code):
                sess = MagicMock()
                sess.get.return_value = _fake_resp(code, text="")
                with patch.object(ce, "is_safe_public_url", return_value=True):
                    rp = ce._load_robots("https://deny.example", sess)
                self.assertEqual(sess.get.call_count, 1)
                self.assertTrue(rp.disallow_all)

    def test_workflow_resume_step_env_and_summary_merge(self):
        import yaml
        from pathlib import Path
        import tempfile
        import json

        wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "contact-enrichment.yml"
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        steps = wf["jobs"]["enrich"]["steps"]
        resume = next(s for s in steps if s.get("name") == "Resume pending mailbox checks after full discovery")
        for var in ("GETPROSPECT_API_KEY", "ENROW_API_KEY", "DATAGMA_API_KEY", "MINELEAD_API_KEY"):
            self.assertIn(var, resume["env"])
        py_src = resume["run"].split("<<'PYMERGE'\n", 1)[1].rsplit("\nPYMERGE", 1)[0]
        with tempfile.TemporaryDirectory() as td:
            art = Path(td) / "artifacts"
            art.mkdir()
            (art / "summary.json").write_text(json.dumps({
                "reserved_api_attempts": {"tinysearch": 4, "getprospect_verify": 2},
                "usage_errors": ["e1"],
                "job_rows_changed": 3,
                "matched_by_role": {"founder": 1},
                "email_verified": {"verified": 1},
            }))
            (art / "backfill.json").write_text(json.dumps({
                "priority": {}, "getprospect": {}, "verified_unrestricted_emails": 2,
                "review_email_checks": {}, "job_queues": {}, "job_queues_expanded": {},
                "target_email_checks": {}, "distinct_target_emails": 2,
                "jobs_with_target_email": 2, "jobs_needing_research": 0, "distinct_review_emails": 0,
                "matched_by_role": {"founder": 2}, "email_verified": {"verified": 2},
                "job_rows_changed": 5, "upsert_errors": 0, "company_write_failures": 0, "job_batch_failures": 0,
                "reserved_api_attempts": {"getprospect_verify": 3, "enrow": 1},
                "usage_errors": ["e2"],
            }))
            import subprocess
            import sys
            subprocess.run([sys.executable, "-c", py_src], cwd=td, check=True)
            merged = json.loads((art / "summary.json").read_text())
        self.assertEqual(merged["reserved_api_attempts"], {"tinysearch": 4, "getprospect_verify": 5, "enrow": 1})
        self.assertEqual(merged["matched_by_role"], {"founder": 2})
        self.assertEqual(merged["email_verified"], {"verified": 2})
        self.assertEqual(merged["usage_errors"], ["e1", "e2"])
        self.assertEqual(merged["job_rows_changed"], 8)


class TestReliabilityFixes(unittest.TestCase):
    def test_legacy_valid_normalized_and_unknown_check_ttl_retry(self):
        now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        job = {
            "source_table": "jobs", "job_id": 1, "company_name": "Acme",
            "company_website": "https://acme.io", "title": "Eng Manager",
            "department": "Engineering", "location": "Berlin, DE",
            "published_at": "2026-12-20", "is_synced": True,
        }
        info = {"company_name": "Acme", "company_website": "https://acme.io", "departments": {"Engineering"}, "openings": [(job, {})]}
        ex = {
            "domain": "acme.io", "employee_count": 80, "headcount_source": "jsonld", "mx_valid": True,
            "primary_name": "Alice Roe", "primary_title": "Head of Engineering",
            "primary_email": "alice@acme.io", "primary_email_verified": "mx_valid",
            "source_provider": "site_crawl",
            "discovery": {"checks": {"alice@acme.io": "valid"}},
        }
        ce._prepare_domain(info, ex)
        self.assertEqual(info["uncovered_dept_gaps"], [])
        self.assertTrue(ce._has_free_target_email("acme.io", info, {}, {}, "hiring_manager"))
        founder_ex = {**ex, "employee_count": 10, "primary_title": "Founder"}
        self.assertTrue(ce._has_verified_founder(founder_ex, info))

        stale_ts = (now - timedelta(days=8)).isoformat()
        fresh_ts = (now - timedelta(days=2)).isoformat()
        hunter = MagicMock(disabled=False)
        hunter.name = "hunter"
        hunter.tracker = None
        hunter.verify_email.return_value = "valid"
        ctx = {
            "domain": "acme.io", "now": now,
            "checks": {"old@acme.io": "unknown", "new@acme.io": "unknown", "legacy@acme.io": "unknown"},
            "checks_at": {"old@acme.io": stale_ts, "new@acme.io": fresh_ts},
            "email_host_mx_cache": {"acme.io": True},
            "target_role": "founder", "all_depts": ["Engineering"],
            "job_managers": [], "job_leads": [], "site_people": [],
            "candidates": [
                {"name": "Old", "title": "Founder", "email": "old@acme.io", "provider": "site_crawl"},
                {"name": "New", "title": "Founder", "email": "new@acme.io", "provider": "site_crawl"},
                {"name": "Leg", "title": "Founder", "email": "legacy@acme.io", "provider": "site_crawl"},
            ],
        }
        ce._enrich_verify(ctx, hunter)
        hunter.verify_email.assert_called_once_with("old@acme.io")
        self.assertEqual(ctx["checks"]["old@acme.io"], "verified")
        self.assertEqual(ctx["checks_at"]["old@acme.io"], now.isoformat())
        self.assertEqual(ctx["hunter_verify_calls"], 1)

    def test_countries_headcount_paths_cards_robots_and_doh_fallback(self):
        info = {"openings": [
            ({"location": "Bengaluru, India (Hybrid)"}, {}),
            ({"location": "Stockholm, Sweden - Remote"}, {}),
            ({"location": "Austin, TX"}, {}),
            ({"location": "San Francisco, CA, USA"}, {}),
            ({"location": "Berlin, DE"}, {}),
            ({"location": "Toronto, CA"}, {}),
            ({"location": "Paris, France"}, {}),
            ({"location": "Tokyo, Japan"}, {}),
        ]}
        self.assertEqual(
            ce._extract_job_countries(info),
            ("India", "Sweden", "United States", "DE", "CA", "France", "Japan"),
        )
        # Weak prose count does not suppress authoritative registries.
        self.assertFalse(ce._is_domain_headcount_resolved(
            {"existing": {}, "job_description": {12}},
            {"text_counts": [12], "structured_counts": []},
            {},
        ))
        self.assertTrue(ce._is_domain_headcount_resolved(
            {"existing": {}}, {"structured_counts": [80], "text_counts": []}, {},
        ))
        # h3 name + h4 title card is extracted.
        html = '<div class="card"><h3>Jane Doe</h3><h4>VP Engineering</h4><a href="mailto:jane@acme.io">jane@acme.io</a></div>'
        people = ce.extract_site_people(html, domain="acme.io", company_name="Acme")
        self.assertEqual(len(people), 1)
        self.assertEqual(people[0]["name"], "Jane Doe")
        self.assertFalse(ce._SKIP_DISCOVERY_PATH_RE.search("/governance"))
        self.assertFalse(ce._SKIP_DISCOVERY_PATH_RE.search("/sustainability-reports/2026"))
        self.assertFalse(ce._SKIP_DISCOVERY_PATH_RE.search("/investors"))
        self.assertFalse(ce._SKIP_DISCOVERY_PATH_RE.search("/press/announcement-1"))
        self.assertTrue(ce._HEADCOUNT_ALLOWED_PATH_RE.match("/about/company"))
        self.assertTrue(ce._HEADCOUNT_ALLOWED_PATH_RE.match("/en/investors/overview"))
        self.assertTrue(ce._STRICT_LLM_JD_RE.search("Ansprechpartner: Max Mustermann"))
        self.assertTrue(ce._STRICT_LLM_JD_RE.search("Yhteyshenkilö: Matti"))
        self.assertTrue(ce._STRICT_LLM_JD_RE.search("Head of Operations"))

        # Robots 403 is recorded instead of silently failing.
        sess = MagicMock()
        sess.get.return_value = _fake_resp(403, text="")
        blocked = []
        with patch.object(ce, "is_safe_public_url", return_value=True):
            rp = ce._load_robots("https://waf.example", sess, blocked_out=blocked)
        self.assertTrue(rp.disallow_all)
        self.assertEqual(blocked, ["403"])

        # Cloudflare DoH fallback kicks in when dns.google returns 503.
        doh_sess = MagicMock()
        doh_sess.get.side_effect = [
            _fake_resp(503, text=""),
            _fake_resp(503, text=""),
            _fake_resp(200, {"Status": 0, "Answer": [{"type": 15, "data": "10 aspmx.l.google.com."}]}),
        ]
        with patch.object(ce.time, "sleep"):
            ok, prov, hosts = ce._query_mx_once("acme.io", doh_sess)
        self.assertEqual((ok, prov), (True, "Google Workspace"))
        self.assertIn("cloudflare-dns.com", doh_sess.get.call_args_list[2].args[0])

    def test_llm_cache_cap_no_updated_at_bump_conflict_cooldown_and_gap_rotation(self):
        capped = ce._cap_llm_cache({f"k{i}": i for i in range(45)}, {"new": 99})
        self.assertEqual(len(capped), ce.MAX_LLM_CACHE_ENTRIES)
        self.assertNotIn("k0", capped)
        self.assertEqual(capped["new"], 99)

        now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        # Conflict cools off for 14 days.
        conflicted = {
            "domain": "conf.io", "headcount_source": "conflict", "enriched_at": now.isoformat(),
            "discovery": {"version": 3, "conflict_checked_at": (now - timedelta(days=3)).isoformat()},
        }
        info = {"departments": set(), "manager_names": set(), "company_description": set(), "job_description": set(), "listing_bands": set(), "openings": []}
        self.assertFalse(ce._should_process_domain(conflicted, 90, now, info=info, paid_enabled=True))
        # Empty-attempt domain rotates behind unattempted domain without altering rediscovered_at.
        g = {
            "a.io": {"existing": {"employee_count": 80, "discovery": {"rediscover_attempted_at": "2027-01-01T10:00:00+00:00"}}, "openings": [({}, {})], "search_gaps": [({}, {})]},
            "b.io": {"existing": {"employee_count": 80, "discovery": {}}, "openings": [({}, {})], "search_gaps": [({}, {})]},
        }
        self.assertEqual([d for d, _ in ce._gap_domains(g)], ["b.io", "a.io"])
        # --only-missing-contacts respects LinkedIn URL.
        li_only = {"enriched_at": now.isoformat(), "employee_count": 50, "primary_email": None, "primary_linkedin_url": "https://linkedin.com/in/x"}
        self.assertFalse(ce._should_process_domain(li_only, 90, now, only_missing_contacts=True))

        # Cache-only llm write omits updated_at.
        saved_payloads = []
        job = {"source_table": "jobs", "job_id": 1, "company_name": "CacheCo", "company_website": "https://cache.io", "title": "Head of Eng", "department": "Engineering", "published_at": "2026-12-20", "is_synced": True}
        ex = {"cache.io": {"domain": "cache.io", "employee_count": 80, "headcount_source": "jsonld", "enriched_at": now.isoformat(), "updated_at": "2026-12-25T00:00:00+00:00", "discovery": {"version": 3, "headcount_claims": {"jsonld": [80]}, "paid_attempted_at": now.isoformat(), "paid_departments": ["Engineering"], "paid_manager_names": []}}}
        llm_mock = MagicMock(enabled=True)
        llm_mock.budget.can_call.return_value = True
        llm_mock.budget.calls_made = 1
        llm_mock.status_counts = {}
        with patch.object(ce, "_save_company", side_effect=lambda _d, r, old: (saved_payloads.append(r), {**old, **r})[1]), \
             patch.object(ce, "_save_jobs", return_value=(0, 0)), \
             patch.object(ce, "extract_with_llm", return_value={"status": "ok", "people": [], "excluded_people": [], "headcount_claims": [], "size_bands": [], "claims": []}):
            ce._run_enrichment_core(
                [job], {("jobs", 1): "Report to Hiring Manager."}, ex,
                dry_run=False, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_web_discovery=True, llm_extractor=llm_mock,
                db=MagicMock(), llm_only=True, now=now,
            )
        self.assertEqual(len(saved_payloads), 1)
        self.assertNotIn("updated_at", saved_payloads[0])

    def test_paid_429_retries_once_and_preserves_verified_primary_on_error(self):
        tracker = ce.CreditTracker(dry_run=True, limits={"hunter": 10})
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(429, {}, headers={"Retry-After": "0"}),
            _fake_resp(200, {"data": {"status": "valid"}}),
        ]
        hunter = ce.HunterProvider("hk", tracker, session=sess)
        with patch.object(ce.time, "sleep"):
            self.assertEqual(hunter.verify_email("alice@acme.io"), "valid")
        self.assertFalse(hunter.disabled)
        self.assertEqual(tracker.run_spend["hunter"], 0.5)

        # Partial failure keeps previously verified primary email.
        old = {
            "domain": "acme.io", "employee_count": 12, "headcount_source": "jsonld",
            "target_role": "founder", "mx_valid": True,
            "primary_name": "Sam Founder", "primary_title": "Founder",
            "primary_email": "sam@acme.io", "primary_email_type": "founder_or_exec",
            "primary_email_verified": "verified", "source_provider": "site_crawl",
            "confidence": "high",
        }
        ctx = {
            "domain": "acme.io", "info": {"company_name": "Acme", "company_website": "https://acme.io", "source_table": "jobs", "jobs_30d": 1, "departments": {"Sales"}},
            "old": old, "prior_discovery": {"getprospect_skipped": {"alice martin": {"email": "alice@acme.io", "reason": "blocked", "at": "2027-01-01T00:00:00+00:00"}}}, "errors": ["crawl:Timeout"],
            "mx_valid": None, "mail_provider": None,
            "site_info": {"emails": [], "people": [], "departments": ["Sales"]},
            "free_hc_info": {}, "web_info": {}, "company_li_source": None, "merged_email_sources": {},
            "blocked": set(), "claims": {}, "headcount_evidence": {},
            "employee_count": 12, "headcount_source": "jsonld",
            "listing_bands": [], "site_bands": [], "reported_bands": [], "bounds": {},
            "size_bucket": "startup_lt30", "target_role": "founder", "is_fuzzy": False,
            "all_depts": ["Sales"], "manager_names": (), "reporting_titles": (),
            "now": datetime(2027, 1, 1, 12, tzinfo=timezone.utc),
            "prior_paid_at": None, "prior_paid_depts": set(), "prior_paid_managers": set(),
            "paid_cooldown_active": False, "is_hm": False, "departments": ["Sales"],
            "search_depts": ["Sales"], "search_managers": [],
            "checks": {}, "checks_at": {}, "candidates": [], "site_people": [],
            "job_managers": [], "job_leads": [], "email_host_mx_cache": {"acme.io": None},
            "skip_site_crawl": False,
        }
        with patch.object(ce, "company_candidates", return_value=[]):
            row = ce._enrich_finalize(ctx, None, None, None)
        self.assertEqual(row["primary_email"], "sam@acme.io")
        self.assertEqual(row["primary_email_verified"], "verified")
        self.assertEqual(
            row["discovery"]["getprospect_skipped"],
            {"alice martin": {"email": "alice@acme.io", "reason": "blocked", "at": "2027-01-01T00:00:00+00:00"}},
        )

    def test_smoke_test_reports_configured_search_keys_and_daemon_pool_timeout(self):
        with patch.dict(os.environ, {"EXA_API_KEY": "x", "BRIGHT_DATA_API_KEY": "b", "FIRECRAWL_API_KEY": "f"}, clear=True):
            out = ce.run_smoke_test()
        self.assertTrue(out["ok"])
        for k in ("exa", "bright_data", "firecrawl"):
            self.assertEqual(out["providers"][k]["status"], "configured_no_free_check")
            self.assertIsNone(out["providers"][k]["ok"])

        def _slow(_d, _i):
            ce.time.sleep(0.5)
            return (True, None, {}, {}, [])

        res, stopped = ce._run_free_checks_parallel([("slow.io", {})], _slow, 1, ce.time.monotonic() + 0.05)
        self.assertTrue(stopped)
        self.assertEqual(res, {})

    def test_audit_state_breakers_hits_and_getprospect_subdomain_raw_descs(self):
        import argparse
        import threading
        import free_headcount as fh

        # 1. Cross-domain free_headcount circuit-breaker skips blocked nordic_registry on domain 2.
        f_state, f_lock = {}, threading.Lock()
        f_calls = []

        def fake_fetch(url, **_kw):
            f_calls.append(url)
            return 403, "blocked", {}, url

        r1 = fh.lookup_free_headcount(
            "alpha.se", "Alpha AB", countries=["SE"], sources=("nordic_registry",),
            fetch_fn=fake_fetch, is_safe_url=lambda _u: True, state=f_state, state_lock=f_lock,
        )
        self.assertEqual(r1["source_statuses"]["nordic_registry"], "blocked")
        after_first = len(f_calls)
        r2 = fh.lookup_free_headcount(
            "beta.se", "Beta AB", countries=["SE"], sources=("nordic_registry",),
            fetch_fn=fake_fetch, is_safe_url=lambda _u: True, state=f_state, state_lock=f_lock,
        )
        self.assertEqual(r2["source_statuses"]["nordic_registry"], "skipped")
        self.assertEqual(len(f_calls), after_first)

        # 2. Transient blocked status in free_headcount_statuses does NOT disable Apollo<=2 recheck.
        now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        jobs = [{
            "source_table": "jobs", "job_id": 1, "id": 1, "company_name": "Tiny Co",
            "company_website": "https://tiny.se", "title": "Engineer", "department": "Engineering",
            "published_at": "2026-12-28", "is_synced": True,
        }]
        blocked_apollo = {
            "domain": "tiny.se", "employee_count": 1, "headcount_source": "apollo",
            "manual_override": False, "enriched_at": now.isoformat(),
            "discovery": {
                "version": 3, "paid_attempted_at": now.isoformat(),
                "free_headcount_statuses": {"nordic_registry": "blocked"},
            },
        }
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "lookup_free_headcount", return_value={
                 "claims": [], "headcount_claims": [], "size_bands": [],
                 "source_statuses": {"open_role_floor": "ok", "wikipedia": "not_found"},
             }) as fhc_mock, \
             patch.object(ce, "discover_web_contacts", return_value={
                 "queries_run": [], "people": [], "emails": [], "excluded_people": [],
                 "source_urls": [], "statuses": {"exa": "ok"},
             }):
            res, _, summary = ce._run_enrichment_core(
                jobs, {}, {"tiny.se": blocked_apollo},
                dry_run=True, skip_site_crawl=True, skip_wikidata=True, skip_llm=True,
                max_workers=1, now=now,
            )
        self.assertTrue(fhc_mock.called)
        self.assertNotIn("nordic_registry", res[0]["discovery"]["free_headcount_statuses"])
        self.assertEqual(summary["free_headcount_hits"], 1)
        self.assertEqual(summary["free_headcount_external_hits"], 0)
        self.assertEqual(summary["free_headcount_hits_by_source"], {"open_role_floor": 1})
        self.assertEqual(summary["web_discovery_hits"], 1)
        self.assertEqual(summary["web_discovery_people_hits"], 0)
        self.assertEqual(summary["web_discovery_hits_by_source"], {"exa": 1})

        # 3. rediscovered_at is NOT stamped when search_plan() == [].
        redisc_row = {
            "domain": "tiny.se", "employee_count": 200, "headcount_source": "wikipedia",
            "mx_valid": True, "source_provider": None, "enriched_at": now.isoformat(),
            "discovery": {"version": 3, "rediscovered_at": "2026-01-01T00:00:00+00:00"},
        }
        with patch.object(ce, "check_mx_details", return_value=(True, None, [])), \
             patch.object(ce, "search_plan", return_value=[]), \
             patch.object(ce, "discover_web_contacts", return_value={
                 "queries_run": ["should_not_count"], "people": [], "emails": [],
                 "excluded_people": [], "source_urls": [], "statuses": {"exa": "ok"},
             }):
            r_rows, _, _ = ce._run_enrichment_core(
                jobs, {}, {"tiny.se": redisc_row},
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_llm=True, rediscover=True, max_workers=1, now=now,
            )
        self.assertEqual(r_rows[0]["discovery"]["rediscovered_at"], "2026-01-01T00:00:00+00:00")

        # 4. Budget-exhausted tracker skips redundant daily re-discovery without forging paid_attempted_at.
        exhausted_tracker = ce.CreditTracker(dry_run=True, limits={"apollo": 10, "hunter": 10, "snov": 10})
        exhausted_tracker.used = {"apollo": 10, "hunter": 10, "snov": 10}
        apollo_ex = MagicMock(disabled=False, tracker=exhausted_tracker)
        apollo_ex.name = "apollo"
        fresh_free = {
            "domain": "tiny.se", "employee_count": 200, "headcount_source": "wikipedia",
            "mx_valid": True, "source_provider": None, "enriched_at": now.isoformat(),
            "discovery": {"version": 3, "site_search_version": 1, "departments": ["Engineering"], "manager_names": []},
        }
        ex_rows, _, ex_summary = ce._run_enrichment_core(
            jobs, {}, {"tiny.se": fresh_free},
            dry_run=True, skip_site_crawl=True, skip_wikidata=True,
            skip_free_headcount=True, skip_web_discovery=True, skip_llm=True,
            apollo=apollo_ex, tracker=exhausted_tracker, now=now,
        )
        self.assertEqual(ex_rows, [])
        self.assertEqual(ex_summary["companies_processed"], 0)

        # 5. run_pipeline GetProspect path loads raw_descs even when company.mx_valid is None/False.
        args = argparse.Namespace(
            days=0, refresh_days=90, limit=0, llm_only=False, rediscover=False,
            getprospect_backfill=True, max_workers=1, dry_run=False, skip_site_crawl=False,
            skip_wikidata=False, skip_free_headcount=False, skip_web_discovery=False,
            skip_llm=True, llm_max_calls=0, only_missing_headcount=False, only_missing_contacts=False,
            csv_out="", job_csv_out="", email_csv_out="", priority_csv_out="",
            priority_gaps_csv_out="", summary_out="", skip_paid=False, smoke_test=False,
            apollo_max_org_enrich=None,
        )
        mock_db = MagicMock()
        mock_db.table.return_value.select.return_value.range.return_value.execute.return_value = MagicMock(data=[])
        mock_db.rpc.return_value.execute.return_value = MagicMock(data=0)
        gp_mock = MagicMock()
        sub_jobs = [{
            "source_table": "jobs", "job_id": 7, "id": 7, "company_name": "Sub Co",
            "company_website": "https://sub.io", "title": "Engineer",
        }]
        sub_existing = {"sub.io": {"domain": "sub.io", "employee_count": 100, "mx_valid": None}}
        with patch.dict(os.environ, {"GETPROSPECT_API_KEY": "gp"}, clear=False), \
             patch.object(ce, "GetProspect", return_value=gp_mock), \
             patch.object(ce, "load_live_jobs", return_value=sub_jobs), \
             patch.object(ce, "load_existing_company_contacts", return_value=sub_existing), \
             patch.object(ce, "load_raw_descriptions", return_value={}) as load_descs, \
             patch.object(ce, "_run_enrichment_core", return_value=([], [], {})):
            ce.run_pipeline(args, db=mock_db)
        self.assertEqual(load_descs.call_args.args[1], sub_jobs)

    def test_apollo_outcomes_circuit_breaker_partial_fix_and_status_preserved(self):
        # 1. Exact outcome counters + unbilled_or_failed_calls + partial-failure stamp.
        tracker = ce.CreditTracker(dry_run=True, limits={"apollo": 10})
        sess = MagicMock()
        sess.get.return_value = _fake_resp(200, {"is_logged_in": True})
        sess.post.side_effect = [
            _fake_resp(200, {"people": [
                {"id": "p1", "title": "VP Sales", "has_email": True, "organization": {"primary_domain": "acme.io"}},
                {"id": "p2", "title": "Director Marketing", "has_email": True, "organization": {"primary_domain": "acme.io"}},
            ]}),
            _fake_resp(200, {"match_confidence": "high", "person": {
                "id": "p1", "name": "Jane Doe", "title": "VP Sales", "email": "jane@acme.io",
                "email_status": "verified", "organization": {"primary_domain": "acme.io"},
            }}),
            _fake_resp(500, {}),
        ]
        ap = ce.ApolloProvider("ak", tracker, session=sess)
        _, _, found = ap.enrich("acme.io", "hiring_manager", departments=["Sales", "Marketing"])
        self.assertEqual(len(found), 1)
        self.assertTrue(ap.last_call_attempted)
        self.assertEqual(ap.last_call_depts, ["Sales", "Marketing"])
        self.assertEqual(ap.outcomes["200_email"], 1)
        self.assertEqual(ap.outcomes["http_500"], 1)
        self.assertEqual(ap.unbilled_or_failed_calls, 1)
        self.assertFalse(ap.match_circuit_open)

        # 2. 200_low_conf and 200_no_email counters.
        sess.post.side_effect = [
            _fake_resp(200, {"match_confidence": "low", "person": {"name": "X"}}),
            _fake_resp(200, {"match_confidence": "high", "person": {"name": "Y", "title": "VP Sales"}}),
        ]
        self.assertIsNone(ap._reveal("acme.io", person_id="p3"))
        self.assertIsNone(ap._reveal("acme.io", person_id="p4"))
        self.assertEqual(ap.outcomes["200_low_conf"], 1)
        self.assertEqual(ap.outcomes["200_no_email"], 1)

        # 3. Five consecutive non-200 / exception people/match calls open the circuit breaker,
        # without disabling organizations/enrich or overwriting the error status with budget_exhausted.
        tr_cb = ce.CreditTracker(dry_run=True, limits={"apollo": 6})
        s_cb = MagicMock()
        s_cb.get.side_effect = [
            _fake_resp(200, {"is_logged_in": True}),
            _fake_resp(200, {"organization": {"estimated_num_employees": 120, "primary_domain": "unk.io"}}),
        ]
        s_cb.post.side_effect = [
            _fake_resp(422, {}),
            _fake_resp(500, {}),
            ce.requests.Timeout("slow"),
            _fake_resp(404, {}),
            _fake_resp(500, {}),
        ]
        cb = ce.ApolloProvider("ak", tr_cb, session=s_cb)
        buf = io.StringIO()
        with redirect_stdout(buf):
            for i in range(6):
                cb._reveal("acme.io", person_id=f"id{i}")
        self.assertTrue(cb.match_circuit_open)
        self.assertFalse(cb.disabled)
        self.assertEqual(s_cb.post.call_count, 5)
        self.assertEqual(cb.outcomes["http_422"], 1)
        self.assertEqual(cb.outcomes["http_500"], 2)
        self.assertEqual(cb.outcomes["http_404"], 1)
        self.assertEqual(cb.outcomes["timeout"], 1)
        self.assertEqual(cb.unbilled_or_failed_calls, 5)
        self.assertIn("circuit opened", buf.getvalue())
        self.assertEqual(tr_cb.last_status["apollo"], "circuit_open_500_match")
        # Even when spend is refused for insufficient balance, budget_exhausted must NOT overwrite error status.
        self.assertFalse(tr_cb.spend("apollo", 2.0))
        self.assertEqual(tr_cb.last_status["apollo"], "circuit_open_500_match")
        tr_cb.limits["apollo"] = 10.0
        # organizations/enrich still runs after match circuit opens.
        emp, _, cands = cb.enrich("unk.io", "unknown")
        self.assertEqual((emp, cands), (120, []))

    def test_new_jobs_prioritized_first_and_org_enrich_not_starved(self):
        # _domain_priority_key places today's new published jobs ahead of old enterprise/manager backlog.
        old_mgr = ("oldmgr.io", {"jobs_30d": 50, "manager_names": ["Boss"], "has_new_job": False, "existing": {"employee_count": 50}})
        old_ent = ("oldent.io", {"jobs_30d": 40, "manager_names": [], "has_new_job": False, "existing": {"employee_count": 500}})
        new_unk = ("newunk.io", {"jobs_30d": 1, "manager_names": [], "has_new_job": True, "existing": {}})
        ordered = [d for d, _ in sorted([old_mgr, old_ent, new_unk], key=ce._domain_priority_key)]
        self.assertEqual(ordered, ["newunk.io", "oldmgr.io", "oldent.io"])

        # load_live_jobs must NOT select created_at (absent on public.jobs_uploadable_wp).
        captured_select = []
        fake_q = MagicMock()
        def _record_select(cols):
            captured_select.append(cols)
            return fake_q
        fake_q.select.side_effect = _record_select
        fake_q.eq.return_value = fake_q
        fake_q.order.return_value = fake_q
        fake_q.gte.return_value = fake_q
        fake_db = MagicMock()
        fake_db.table.return_value = fake_q
        with patch.object(ce, "_fetch_all_rows", side_effect=lambda fn: (fn(), [])[1]):
            ce.load_live_jobs(fake_db)
        self.assertEqual(len(captured_select), 1)
        self.assertNotIn("created_at", captured_select[0])

        # In _run_enrichment_core, org_enrich reserve protects unknown domains from people/match draining balance to 0.
        now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        jobs = [
            {"source_table": "jobs", "job_id": 1, "company_name": "Ent", "company_website": "https://ent.io", "title": "Solar Engineer", "published_at": "2026-12-20", "is_synced": True},
            {"source_table": "jobs", "job_id": 2, "company_name": "Luminous", "company_website": "https://luminous.io", "title": "ESG Analyst", "published_at": "2027-01-01", "is_synced": True},
        ]
        existing = {
            "ent.io": {
                "domain": "ent.io", "employee_count": 500, "headcount_source": "jsonld",
                "mx_valid": True, "enriched_at": "2026-09-01T00:00:00+00:00",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [500]}},
            },
        }
        # Only 1 credit left: luminous.io (new + unknown) MUST get organizations/enrich, ent.io gets 0.
        tracker = ce.CreditTracker(dry_run=True, limits={"apollo": 1.0})
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(200, {"is_logged_in": True}),
            _fake_resp(200, {"organization": {"estimated_num_employees": 1200, "primary_domain": "luminous.io"}}),
        ]
        apollo = ce.ApolloProvider("ak", tracker, session=sess, max_org_enrich=10)
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])), redirect_stdout(io.StringIO()):
            res, _, summary = ce._run_enrichment_core(
                jobs, {}, existing,
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_web_discovery=True, skip_llm=True, max_workers=1,
                apollo=apollo, tracker=tracker, today=now.date(), now=now,
            )
        self.assertEqual(summary["credits_by_endpoint"].get("apollo:organizations/enrich"), 1.0)
        self.assertEqual(summary["credits_by_endpoint"].get("apollo:people/match", 0.0), 0.0)
        lum = next(r for r in res if r["domain"] == "luminous.io")
        self.assertEqual(lum["employee_count"], 1200)

        # Even when ent.io runs ahead of an OLD unknown domain with 2 credits total, reserve keeps 1 credit for org enrich.
        jobs2 = [
            {"source_table": "jobs", "job_id": 1, "company_name": "Ent", "company_website": "https://ent.io", "title": "Sales Manager", "published_at": "2026-12-20", "is_synced": True},
            {"source_table": "jobs", "job_id": 2, "company_name": "Unk", "company_website": "https://unk.io", "title": "ESG Analyst", "published_at": "2026-12-20", "is_synced": True},
        ]
        tracker2 = ce.CreditTracker(dry_run=True, limits={"apollo": 2.0})
        sess2 = MagicMock()
        sess2.get.side_effect = [
            _fake_resp(200, {"is_logged_in": True}),
            _fake_resp(200, {"organization": {"estimated_num_employees": 80, "primary_domain": "unk.io"}}),
        ]
        sess2.post.side_effect = [
            _fake_resp(200, {"people": [{"id": "e1", "title": "VP Sales", "has_email": True, "organization": {"primary_domain": "ent.io"}}]}),
            _fake_resp(200, {"match_confidence": "low", "person": {}}),
        ]
        apollo2 = ce.ApolloProvider("ak", tracker2, session=sess2, max_org_enrich=10)
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])), redirect_stdout(io.StringIO()):
            _, _, summary2 = ce._run_enrichment_core(
                jobs2, {}, existing,
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_web_discovery=True, skip_llm=True, max_workers=1,
                apollo=apollo2, tracker=tracker2, today=now.date(), now=now,
            )
        self.assertEqual(summary2["credits_by_endpoint"].get("apollo:people/match"), 1.0)
        self.assertEqual(summary2["credits_by_endpoint"].get("apollo:organizations/enrich"), 1.0)

    def test_hunter_sync_account_clamps_spend_and_handles_errors(self):
        # Unified calls payload clamps local 50 to real remaining (50 - 48 = 2).
        tr = ce.CreditTracker(dry_run=True, limits={"hunter": 50.0})
        s = MagicMock()
        s.get.return_value = _fake_resp(200, {
            "data": {"reset_date": "2027-01-15", "calls": {"available": 50, "used": 48}}
        })
        h = ce.HunterProvider("hk", tr, session=s)
        info = h.sync_account()
        self.assertTrue(info["ok"])
        self.assertEqual(info["remaining"], 2.0)
        self.assertEqual(info["reset_date"], "2027-01-15")
        self.assertEqual(tr.remaining("hunter"), 2.0)
        self.assertEqual(tr.limits["hunter"], 50.0)
        self.assertTrue(tr.spend("hunter", 2.0))
        self.assertEqual(tr.remaining("hunter"), 0.0)
        self.assertFalse(tr.spend("hunter", 1.0))

        # Split requests.searches / requests.verifications tracks independently.
        tr_split = ce.CreditTracker(dry_run=True, limits={"hunter": 50.0})
        s_split = MagicMock()
        s_split.get.side_effect = [
            _fake_resp(200, {"data": {"reset_date": "2027-02-01", "requests": {
                "searches": {"available": 25, "used": 25},
                "verifications": {"available": 50, "used": 49},
            }}}),
            _fake_resp(200, {"data": {"status": "valid"}}),
        ]
        h_split = ce.HunterProvider("hk", tr_split, session=s_split)
        split_info = h_split.sync_account()
        self.assertEqual(split_info["searches_remaining"], 0.0)
        self.assertEqual(split_info["verifications_remaining"], 1.0)
        self.assertEqual(h_split.enrich("acme.io", "founder"), [])
        self.assertEqual(h_split.verify_email("ava@acme.io"), "valid")

        # 404 or network error does not crash or disable Hunter.
        s_err = MagicMock()
        s_err.get.return_value = _fake_resp(404, {})
        h_err = ce.HunterProvider("hk", ce.CreditTracker(dry_run=True, limits={"hunter": 10.0}), session=s_err)
        err_info = h_err.sync_account()
        self.assertFalse(err_info["ok"])
        self.assertEqual(err_info["status"], "http_404")
        self.assertFalse(h_err.disabled)

    def test_daily_feedback_summary_and_log_line(self):
        now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        jobs = [
            {
                "source_table": "jobs", "job_id": 1, "company_name": "Alpha",
                "company_website": "https://alpha.io", "title": "Solar Engineer",
                "published_at": "2027-01-01", "is_synced": True,
            },
            {
                "source_table": "jobs", "job_id": 2, "company_name": "Beta",
                "company_website": "https://beta.io", "title": "ESG Analyst",
                "published_at": "2027-01-01", "is_synced": True,
            },
            {
                "source_table": "jobs", "job_id": 3, "company_name": "Gamma",
                "company_website": "https://gamma.io", "title": "Policy Lead",
                "published_at": "2026-12-10", "is_synced": True,
            },
        ]
        descs = {("jobs", 1): "Please reach ava@alpha.io for details."}
        existing = {
            "alpha.io": {
                "domain": "alpha.io", "employee_count": 10, "headcount_source": "jsonld",
                "mx_valid": True, "enriched_at": "2026-09-01T00:00:00+00:00",
                "primary_name": "Ava Rao", "primary_title": "Founder",
                "primary_email": "ava@alpha.io", "primary_email_verified": "verified",
                "source_provider": "hunter",
                "discovery": {"version": 3, "headcount_claims": {"jsonld": [10]}, "checks": {"ava@alpha.io": "verified"}},
            },
        }
        buf = io.StringIO()
        tr = ce.CreditTracker(dry_run=True, limits={"apollo": 10.0, "hunter": 10.0})
        hu = ce.HunterProvider("hk", tr, session=MagicMock())
        hu.disabled = True
        hu.account_info = {"ok": True, "status": "ok", "remaining": 7.5, "reset_date": "2027-01-20"}
        ap = ce.ApolloProvider("ak", tr, session=MagicMock())
        ap.disabled = True
        ap.outcomes["http_422"] = 2
        ap.unbilled_or_failed_calls = 2
        ap._health_checked = True
        with patch.object(ce, "check_mx_details", return_value=(True, "Google", [])), redirect_stdout(buf):
            _, _, summary = ce._run_enrichment_core(
                jobs, descs, existing,
                dry_run=True, skip_site_crawl=True, skip_wikidata=True,
                skip_free_headcount=True, skip_web_discovery=True, skip_llm=True, max_workers=1,
                apollo=ap, hunter=hu, tracker=tr, today=now.date(), now=now,
            )
        df = summary["daily_feedback"]
        self.assertEqual(df["new_jobs_24h"], 2)
        self.assertEqual(df["new_jobs_with_verified_email"], {"total": 1, "target": 1, "review": 0})
        self.assertEqual(df["new_jobs_verified_pct"], {"total": 50.0, "target": 50.0, "review": 0.0})
        self.assertEqual(df["new_jobs_miss_breakdown"], {"missing_headcount": 1, "missing_contact": 0, "restricted": 0})
        self.assertEqual(df["budget_health"]["apollo"]["unbilled_or_failed_calls"], 2)
        self.assertEqual(df["budget_health"]["apollo"]["outcomes"], {"http_422": 2})
        self.assertEqual(df["budget_health"]["hunter"]["real_remaining"], 7.5)
        self.assertEqual(df["budget_health"]["hunter"]["reset_date"], "2027-01-20")
        self.assertEqual(summary["apollo_outcomes"], {"http_422": 2})
        self.assertEqual(summary["apollo_unbilled_or_failed_calls"], 2)
        self.assertIn("Apollo non-200/error outcomes", buf.getvalue())
        self.assertIn("DAILY_FEEDBACK_JSON=", buf.getvalue())
        line = next(l for l in buf.getvalue().splitlines() if l.startswith("DAILY_FEEDBACK_JSON="))
        parsed_line = json.loads(line.split("=", 1)[1])
        self.assertEqual(parsed_line["new_jobs_24h"], 2)

    def test_rejects_job_description_heading_and_prose_title_from_site_crawl(self):
        self.assertFalse(ce._looks_like_person_name("Job Description"))
        self.assertFalse(ce._looks_like_person_name("Role Description"))
        self.assertFalse(ce._looks_like_person_name("Position Description"))
        self.assertFalse(ce._looks_like_person_name("Job Overview"))
        self.assertTrue(ce._looks_like_person_name("Job Cohen"))
        self.assertEqual(
            ce._clean_title("An Engineering Manager :The role will typically involve the following"),
            "",
        )
        self.assertEqual(ce._clean_title("Head of Engineering: Europe"), "Head of Engineering: Europe")
        html = (
            "<div><h2>Job Description</h2>"
            "<p>An Engineering Manager :The role will typically involve the following</p></div>"
            "<div><h2>Priya Nair</h2><p>VP of Engineering</p></div>"
        )
        people = ce.extract_site_people(html, domain="assystem.com", company_name="Assystem")
        self.assertEqual([p["name"] for p in people], ["Priya Nair"])

    def test_size_bucket_300_500_boundary_and_open_floor_does_not_suppress_free_hc(self):
        self.assertEqual(
            ce.company_size({"headcount_source": "site_range", "employee_min": 300, "employee_max": 500}),
            ("enterprise_gt300", "hiring_manager", False),
        )
        self.assertEqual(
            ce.company_size({"headcount_source": "site_range", "employee_min": 300, "employee_max": 300}),
            ("mid_30_300", "hiring_manager", False),
        )
        self.assertEqual(
            ce.company_size({"headcount_source": "site_range", "employee_min": 200, "employee_max": 500}),
            ("unknown", "hiring_manager", False),
        )
        self.assertEqual(
            ce.company_size({"headcount_source": "reported_range", "employee_min": 301, "employee_max": 5_000_000}),
            ("enterprise_gt300", "hiring_manager", False),
        )
        # Open-ended stale floor from Wikidata must NOT suppress Wikipedia/SEC/registry lookups.
        self.assertFalse(ce._is_domain_headcount_resolved(
            {"existing": {}},
            {},
            {"employee_count": None, "size_bands": [(30, 5_000_000)]},
        ))
        # Closed authoritative band still counts as resolved.
        self.assertTrue(ce._is_domain_headcount_resolved(
            {"existing": {}},
            {"structured_size_bands": [(50, 100)]},
            {},
        ))

    def test_hunter_429_retries_with_backoff_and_does_not_disable_on_first_exhaustion(self):
        tr = ce.CreditTracker(dry_run=True, limits={"hunter": 20.0})
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(429, {}, headers={"Retry-After": "1"}),
            _fake_resp(429, {}, headers={"Retry-After": "2"}),
            _fake_resp(200, {"data": {"emails": [{"value": "ava@acme.io", "first_name": "Ava", "last_name": "Rao", "position": "Founder", "verification": {"status": "valid"}}]}}),
            _fake_resp(429, {}),
            _fake_resp(429, {}),
            _fake_resp(429, {}),
            _fake_resp(429, {}),
        ]
        hu = ce.HunterProvider("hk", tr, session=sess, min_interval_sec=0.0, max_429_retries=3)
        with patch.object(ce.time, "sleep") as m_sleep:
            cands = hu.enrich("acme.io", "founder")
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["email"], "ava@acme.io")
            self.assertFalse(hu.disabled)
            self.assertEqual([c.args[0] for c in m_sleep.call_args_list], [1.0, 2.0])
            # Exhausting all retries on one domain does NOT disable Hunter for the rest of the run.
            self.assertEqual(hu.enrich("beta.io", "founder"), [])
            self.assertFalse(hu.disabled)
            self.assertEqual(tr.last_status["hunter"], "http_429_domain-search")
            self.assertEqual(hu.errors["http_429"], 1)

        # Three consecutive exhausted 429 requests DO disable Hunter.
        tr2 = ce.CreditTracker(dry_run=True, limits={"hunter": 20.0})
        sess2 = MagicMock()
        sess2.get.return_value = _fake_resp(429, {})
        hu2 = ce.HunterProvider("hk", tr2, session=sess2, min_interval_sec=0.0, max_429_retries=1)
        with patch.object(ce.time, "sleep"):
            hu2.enrich("d1.io", "founder")
            self.assertFalse(hu2.disabled)
            hu2.enrich("d2.io", "founder")
            self.assertFalse(hu2.disabled)
            hu2.enrich("d3.io", "founder")
            self.assertTrue(hu2.disabled)

    def test_apollo_max_credits_per_run_paces_monthly_budget(self):
        tracker = ce.CreditTracker(dry_run=True, limits={"apollo": 75.0})
        sess = MagicMock()
        sess.get.side_effect = [
            _fake_resp(200, {"is_logged_in": True}),
            _fake_resp(200, {"organization": {"estimated_num_employees": 500, "primary_domain": "u1.io"}}),
            _fake_resp(200, {"organization": {"estimated_num_employees": 500, "primary_domain": "u2.io"}}),
        ]
        ap = ce.ApolloProvider("ak", tracker, session=sess, max_org_enrich=10, max_credits_per_run=2)
        self.assertEqual(ap.enrich("u1.io", "unknown")[0], 500)
        self.assertEqual(ap.enrich("u2.io", "unknown")[0], 500)
        # 3rd call hits per-run cap while monthly budget still has 73 credits left.
        self.assertEqual(ap.enrich("u3.io", "unknown"), (None, None, []))
        self.assertEqual(tracker.run_spend["apollo"], 2.0)
        self.assertEqual(tracker.remaining("apollo"), 73.0)
        self.assertEqual(tracker.last_status["apollo"], "run_budget_exhausted")
        with self.assertRaises(ValueError):
            ce.ApolloProvider("ak", tracker, max_credits_per_run=-1)


if __name__ == "__main__":
    unittest.main()
