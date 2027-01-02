"""Offline unit tests for free_headcount.py. No live network or paid APIs."""

from __future__ import annotations

import base64
import json
import socket
import time
import unittest
from unittest.mock import patch

import free_headcount as fh


def _make_router(routes):
    """Return (fetch_fn, calls) serving canned responses keyed by URL or substring."""
    calls = []

    def fetch_fn(url, *, headers=None, timeout=None, max_bytes=None):
        calls.append({"url": url, "headers": dict(headers or {}), "timeout": timeout, "max_bytes": max_bytes})
        if url in routes:
            val = routes[url]
        else:
            val = next((v for k, v in routes.items() if k in url), None)
        if val is None:
            return (404, "", {}, url)
        if callable(val):
            return val(url, headers or {})
        return val

    return fetch_fn, calls


class OpenRoleFloorTests(unittest.TestCase):
    def test_below_threshold_skipped(self):
        titles = [f"Engineer {i}" for i in range(29)]
        claim = fh.compute_open_role_floor(titles)
        self.assertEqual(claim["status"], "skipped")
        self.assertIsNone(claim["count"])
        self.assertIsNone(claim["min"])
        self.assertIsNone(claim["max"])

    def test_deduplicates_case_whitespace_and_gender_markers(self):
        titles = []
        for i in range(20):
            titles.append(f"Senior Engineer {i} (m/f/d)")
            titles.append(f"  senior  engineer  {i}  ")
        claim = fh.compute_open_role_floor(titles)
        self.assertEqual(claim["status"], "skipped")

    def test_meets_threshold_returns_conservative_floor_band_no_exact_count(self):
        titles = [f"Role {i}" for i in range(34)] + ["Role 0 (f/m/d)", "N/A", " "]
        claim = fh.compute_open_role_floor(titles)
        self.assertEqual(claim["status"], "ok")
        self.assertEqual(claim["source"], "open_role_floor")
        self.assertIsNone(claim["count"])
        self.assertEqual((claim["min"], claim["max"]), (34, fh.MAX_EMPLOYEES))
        self.assertIsNone(claim["source_url"])

    def test_verified_open_job_count_ignores_bool(self):
        self.assertEqual(fh.compute_open_role_floor([], open_job_count=True, threshold=1)["status"], "skipped")
        claim = fh.compute_open_role_floor(["Lead Engineer"], open_job_count=42)
        self.assertEqual(claim["status"], "ok")
        self.assertEqual((claim["min"], claim["max"]), (42, fh.MAX_EMPLOYEES))


class SecEdgarTests(unittest.TestCase):
    def _tickers(self, entries):
        return (200, json.dumps({str(i): row for i, row in enumerate(entries)}), {"Content-Type": "application/json"}, fh.SEC_TICKERS_URL)

    def _submissions(self, cik, name, *, website="", state="CA", form="10-K", filing_date="2025-11-01", acc="0000320193-25-000106", doc="aapl-20250927.htm"):
        url = fh.SEC_SUBMISSIONS_URL.format(cik=f"{cik:010d}")
        payload = {
            "cik": f"{cik:010d}",
            "name": name,
            "website": website,
            "addresses": {"business": {"stateOrCountry": state}},
            "filings": {
                "recent": {
                    "form": [form],
                    "accessionNumber": [acc],
                    "filingDate": [filing_date],
                    "primaryDocument": [doc],
                }
            },
        }
        return url, (200, json.dumps(payload), {"Content-Type": "application/json"}, url)

    def test_extracts_exact_10k_count_with_union_clause_and_sends_descriptive_ua(self):
        sub_url, sub_resp = self._submissions(320193, "Apple Inc.", website="https://www.apple.com")
        filing_url = fh.SEC_ARCHIVES_URL.format(cik_num=320193, accession="000032019325000106", doc="aapl-20250927.htm")
        filing_html = (
            "<html><body><h2>Item 1. Business - Human Capital</h2>"
            "<p>As of September 27, 2025, the Company had approximately 164,000 full-time equivalent employees, "
            "including 3,200 represented by a union. We hired 4,500 new employees during 2025.</p>"
            "</body></html>"
        )
        fetch_fn, calls = _make_router({
            fh.SEC_TICKERS_URL: self._tickers([{"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}]),
            sub_url: sub_resp,
            filing_url: (200, filing_html, {"Content-Type": "text/html"}, filing_url),
        })
        cache = {}
        claim = fh.lookup_sec_edgar(
            "apple.com",
            "Apple",
            countries=("US",),
            fetch_fn=fetch_fn,
            is_safe_url=lambda u: True,
            sec_tickers_cache=cache,
            current_year=2026,
        )
        self.assertEqual(claim["status"], "ok")
        self.assertEqual(claim["count"], 164000)
        self.assertIsNone(claim["min"])
        self.assertEqual(claim["source_url"], filing_url)
        self.assertIn("@", calls[0]["headers"]["User-Agent"])
        self.assertIn("data", cache)

        # Second call reuses tickers cache without re-fetching company_tickers.json.
        calls.clear()
        claim2 = fh.lookup_sec_edgar(
            "apple.com",
            "Apple",
            countries=("US",),
            fetch_fn=fetch_fn,
            is_safe_url=lambda u: True,
            sec_tickers_cache=cache,
            current_year=2026,
        )
        self.assertEqual(claim2["count"], 164000)
        self.assertFalse(any(c["url"] == fh.SEC_TICKERS_URL for c in calls))

    def test_extracts_floor_range_and_thousand_without_inventing_midpoints(self):
        c_floor = fh.extract_sec_employee_claim(
            "Human Capital. As of Dec 31, 2025, we employed more than 10,000 employees worldwide.",
            current_year=2026,
        )
        self.assertEqual((c_floor["count"], c_floor["min"], c_floor["max"]), (None, 10000, fh.MAX_EMPLOYEES))

        c_plus = fh.extract_sec_employee_claim(
            "Human Capital. Our global workforce includes 5,000+ employees across offices.",
            current_year=2026,
        )
        self.assertEqual((c_plus["count"], c_plus["min"], c_plus["max"]), (None, 5000, fh.MAX_EMPLOYEES))

        c_range = fh.extract_sec_employee_claim(
            "Human Capital. As of Dec 31, 2025, we had between 1,000 and 1,500 employees.",
            current_year=2026,
        )
        self.assertEqual((c_range["count"], c_range["min"], c_range["max"]), (None, 1000, 1500))

        c_k = fh.extract_sec_employee_claim(
            "Human Capital. As of Dec 31, 2025, we employed approximately 12.5 thousand employees globally serving 2 million customers.",
            current_year=2026,
        )
        self.assertEqual(c_k["count"], 12500)

    def test_rejects_noisy_counts_and_stale_disclosures(self):
        noisy = (
            "Human Capital. In 2025 we hired 500 new employees and terminated 200 former employees. "
            "We serve 250 million customers. 300 employees are represented by a union."
        )
        self.assertIsNone(fh.extract_sec_employee_claim(noisy, current_year=2026))
        stale = "Human Capital. As of December 31, 2021, we had approximately 4,200 full-time employees."
        self.assertIsNone(fh.extract_sec_employee_claim(stale, current_year=2026))
        for phrase in ("up to 25 employees", "no more than 25 employees", "below 25 employees", "at most 25 employees"):
            txt = f"Human Capital. As of 2025 we had {phrase}."
            self.assertIsNone(fh.extract_sec_employee_claim(txt, current_year=2026), phrase)

    def test_rejects_homonyms_and_unverified_single_token_names(self):
        fetch_homonym, _ = _make_router({
            fh.SEC_TICKERS_URL: self._tickers([{"cik_str": 11111, "ticker": "APXL", "title": "Apex Logistics Inc."}]),
        })
        c1 = fh.lookup_sec_edgar("apex.io", "Apex", fetch_fn=fetch_homonym, is_safe_url=lambda u: True, current_year=2026)
        self.assertEqual(c1["status"], "not_found")

        # Single token without submissions website AND without domain mention (or only substring match) -> ambiguous.
        sub_url, sub_resp = self._submissions(22222, "Apex Inc.", website="", doc="apex-2025.htm")
        filing_url = fh.SEC_ARCHIVES_URL.format(cik_num=22222, accession="000032019325000106", doc="apex-2025.htm")
        fetch_single, _ = _make_router({
            fh.SEC_TICKERS_URL: self._tickers([{"cik_str": 22222, "ticker": "APX", "title": "Apex Inc."}]),
            sub_url: sub_resp,
            filing_url: (200, "Human Capital. See apex.iot and myapex.io. We had 900 employees as of 2025.", {"Content-Type": "text/html"}, filing_url),
        })
        c2 = fh.lookup_sec_edgar("apex.io", "Apex", fetch_fn=fetch_single, is_safe_url=lambda u: True, current_year=2026)
        self.assertEqual(c2["status"], "ambiguous")

        # Exact domain boundary (www.apex.io.) passes single-token check.
        fetch_single_ok, _ = _make_router({
            fh.SEC_TICKERS_URL: self._tickers([{"cik_str": 22222, "ticker": "APX", "title": "Apex Inc."}]),
            sub_url: sub_resp,
            filing_url: (200, "Human Capital. Visit www.apex.io. As of 2025 we had 900 employees.", {"Content-Type": "text/html"}, filing_url),
        })
        c2_ok = fh.lookup_sec_edgar("apex.io", "Apex", fetch_fn=fetch_single_ok, is_safe_url=lambda u: True, current_year=2026)
        self.assertEqual(c2_ok["status"], "ok")
        self.assertEqual(c2_ok["count"], 900)

        # Conflicting submissions website rejected.
        sub_url3, sub_resp3 = self._submissions(33333, "Apex Inc.", website="https://apexlogistics.com")
        fetch_mismatch, _ = _make_router({
            fh.SEC_TICKERS_URL: self._tickers([{"cik_str": 33333, "ticker": "APX", "title": "Apex Inc."}]),
            sub_url3: sub_resp3,
        })
        c3 = fh.lookup_sec_edgar("apex.io", "Apex", fetch_fn=fetch_mismatch, is_safe_url=lambda u: True, current_year=2026)
        self.assertEqual(c3["status"], "not_found")

        # Ambiguous duplicate CIK matches rejected.
        fetch_dup, _ = _make_router({
            fh.SEC_TICKERS_URL: self._tickers([
                {"cik_str": 44444, "ticker": "NGA", "title": "Northgrid Energy Inc."},
                {"cik_str": 55555, "ticker": "NGB", "title": "Northgrid Energy Corp."},
            ]),
        })
        c4 = fh.lookup_sec_edgar("northgrid.io", "Northgrid Energy", fetch_fn=fetch_dup, is_safe_url=lambda u: True, current_year=2026)
        self.assertEqual(c4["status"], "ambiguous")


class CompaniesHouseTests(unittest.TestCase):
    def test_api_path_uses_basic_auth_and_parses_latest_ixbrl_employee_count(self):
        search_url = f"{fh.CH_API_BASE}/search/companies?q=Northgrid%20Energy&items_per_page=5"
        fh_url = f"{fh.CH_API_BASE}/company/12345678/filing-history?category=accounts&items_per_page=3"
        meta_url = "https://document-api.company-information.service.gov.uk/document/doc123"
        doc_url = "https://document-api.company-information.service.gov.uk/document/doc123/content"
        ixbrl = (
            "<html><body>"
            "<ix:nonFraction name='core:AverageNumberEmployeesDuringPeriod' contextRef='D20230101-20231231'>72</ix:nonFraction>"
            "<ix:nonFraction name='core:AverageNumberEmployeesDuringPeriod' contextRef='FY2024'>88</ix:nonFraction>"
            "</body></html>"
        )
        fetch_fn, calls = _make_router({
            search_url: (200, json.dumps({"items": [
                {"company_number": "99999999", "title": "NORTHGRID ENERGY LIMITED", "company_status": "dissolved"},
                {"company_number": "12345678", "title": "NORTHGRID ENERGY LIMITED", "company_status": "active", "address": {"country": "United Kingdom"}},
            ]}), {"Content-Type": "application/json"}, search_url),
            fh_url: (200, json.dumps({"items": [{"links": {"document_metadata": meta_url}}]}), {"Content-Type": "application/json"}, fh_url),
            meta_url: (200, json.dumps({
                "resources": {"application/xhtml+xml": {}},
                "links": {"document": "/document/doc123/content"},
            }), {"Content-Type": "application/json"}, meta_url),
            doc_url: (200, ixbrl, {"Content-Type": "application/xhtml+xml"}, doc_url),
        })
        claim = fh.lookup_companies_house(
            "northgrid.co.uk",
            "Northgrid Energy",
            countries=("GB",),
            api_key="test-key",
            fetch_fn=fetch_fn,
            is_safe_url=lambda u: True,
        )
        expected_auth = "Basic " + base64.b64encode(b"test-key:").decode("ascii")
        self.assertEqual(calls[0]["headers"]["Authorization"], expected_auth)
        self.assertEqual(claim["status"], "ok")
        self.assertEqual(claim["count"], 88)
        self.assertEqual(claim["source_url"], f"{fh.CH_WEB_BASE}/company/12345678")

    def test_api_path_pdf_only_returns_not_found(self):
        search_url = f"{fh.CH_API_BASE}/search/companies?q=Northgrid%20Energy&items_per_page=5"
        fh_url = f"{fh.CH_API_BASE}/company/12345678/filing-history?category=accounts&items_per_page=3"
        meta_url = "https://document-api.company-information.service.gov.uk/document/pdfonly"
        fetch_fn, _ = _make_router({
            search_url: (200, json.dumps({"items": [
                {"company_number": "12345678", "title": "NORTHGRID ENERGY LTD", "company_status": "active"},
            ]}), {}, search_url),
            fh_url: (200, json.dumps({"items": [{"links": {"document_metadata": meta_url}}]}), {}, fh_url),
            meta_url: (200, json.dumps({"resources": {"application/pdf": {}}, "links": {"document": "/document/pdfonly/content"}}), {}, meta_url),
        })
        claim = fh.lookup_companies_house(
            "northgrid.co.uk", "Northgrid Energy", api_key="k", fetch_fn=fetch_fn, is_safe_url=lambda u: True
        )
        self.assertEqual(claim["status"], "not_found")

    def test_web_fallback_parses_html_accounts_table_and_rejects_homonyms(self):
        search_html = """
        <ul id="results">
          <li class="type-company">
            <a class="govuk-link" href="/company/01234567">APEX LOGISTICS LIMITED</a>
            <span class="status">Active</span>
          </li>
          <li class="type-company">
            <a class="govuk-link" href="/company/07654321">GREEN GRID SOLAR LIMITED</a>
            <span class="status">Active</span>
          </li>
        </ul>
        """
        fh_html = '<a href="/company/07654321/filing-history/abc/document?format=xhtml">View iXBRL</a>'
        accounts_html = "<table><tr><th>Average number of employees during the year</th><td>47</td></tr></table>"
        fetch_fn, _ = _make_router({
            f"{fh.CH_WEB_BASE}/search/companies?q=Green%20Grid%20Solar": (200, search_html, {}, f"{fh.CH_WEB_BASE}/search/companies?q=Green%20Grid%20Solar"),
            f"{fh.CH_WEB_BASE}/company/07654321/filing-history?filter=accounts": (200, fh_html, {}, f"{fh.CH_WEB_BASE}/company/07654321/filing-history?filter=accounts"),
            f"{fh.CH_WEB_BASE}/company/07654321/filing-history/abc/document?format=xhtml": (200, accounts_html, {}, f"{fh.CH_WEB_BASE}/company/07654321/filing-history/abc/document?format=xhtml"),
        })
        claim = fh.lookup_companies_house(
            "greengridsolar.co.uk", "Green Grid Solar", fetch_fn=fetch_fn, is_safe_url=lambda u: True
        )
        self.assertEqual(claim["status"], "ok")
        self.assertEqual(claim["count"], 47)

        # Single-token "Apex" does NOT match "APEX LOGISTICS LIMITED".
        fetch_apex, _ = _make_router({
            f"{fh.CH_WEB_BASE}/search/companies?q=Apex": (200, search_html, {}, f"{fh.CH_WEB_BASE}/search/companies?q=Apex"),
        })
        c_apex = fh.lookup_companies_house("apex.co.uk", "Apex", fetch_fn=fetch_apex, is_safe_url=lambda u: True)
        self.assertEqual(c_apex["status"], "not_found")


class NordicRegistryTests(unittest.TestCase):
    def test_allabolag_next_data_prefers_group_count_latest_year_and_ignores_social_url(self):
        next_payload = {
            "props": {
                "pageProps": {
                    "breadcrumb": {"name": "Start"},
                    "ceo": {"name": "Jane Doe"},
                    "company": {
                        "legalName": "AFRY AB",
                        "website": "https://www.afry.com",
                        "url": "https://www.linkedin.com/company/afry",
                        "status": "Aktiv",
                        "employees": 52,
                    },
                    "corporateAccounts": [
                        {"year": "2023", "numEmployees": 18200},
                        {"year": "2024", "numEmployees": 18900},
                    ],
                }
            }
        }
        search_html = (
            '<a href="/5561888560/afry-ab">AFRY AB</a>'
            '<a href="/5561234567/afry-infrastructure-ab">AFRY Infrastructure AB</a>'
        )
        comp_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_payload)}</script>'
        fetch_fn, _ = _make_router({
            "https://www.allabolag.se/what/AFRY": (200, search_html, {}, "https://www.allabolag.se/what/AFRY"),
            "https://www.allabolag.se/5561888560/afry-ab": (200, comp_html, {}, "https://www.allabolag.se/5561888560/afry-ab"),
        })
        claim = fh.lookup_nordic_registry(
            "afry.com", "AFRY", countries=("SE",), fetch_fn=fetch_fn, is_safe_url=lambda u: True
        )
        self.assertEqual(claim["status"], "ok")
        self.assertEqual(claim["count"], 18900)
        self.assertIn("allabolag.se", claim["raw_text"])

    def test_swedish_range_and_norwegian_proff_and_inactive_rejection(self):
        html_range = (
            "<html><body><h1>Nordic Wind AB</h1>"
            "<dl><dt>Antal anställda</dt><dd>20–49</dd>"
            "<dt>Hemsida</dt><dd>https://nordicwind.se</dd></dl></body></html>"
        )
        info = fh.parse_bolagsfakta_company_html(html_range, source_url="https://www.bolagsfakta.se/5560000000-nordic-wind-ab")
        claim = fh._nordic_info_to_claim(info, "nordicwind.se", "Nordic Wind", {"SE"})
        self.assertEqual(claim["status"], "ok")
        self.assertIsNone(claim["count"])
        self.assertEqual((claim["min"], claim["max"]), (20, 49))

        html_no = (
            "<html><body><h1>Fjord Grid AS</h1>"
            "<table><tr><th>Antall ansatte</th><td>1\u00a0250</td></tr>"
            "<tr><th>Hjemmeside</th><td>https://fjordgrid.no</td></tr></table></body></html>"
        )
        info_no = fh.parse_proff_company_html(html_no, source_url="https://www.proff.no/selskap/fjord-grid/123", country="NO")
        claim_no = fh._nordic_info_to_claim(info_no, "fjordgrid.no", "Fjord Grid", {"NO"})
        self.assertEqual(claim_no["status"], "ok")
        self.assertEqual(claim_no["count"], 1250)

        html_dead = (
            "<html><body><h1>Nordic Wind AB</h1>"
            "<table><tr><th>Status</th><td>Avregistrerad</td></tr>"
            "<tr><th>Anställda</th><td>40</td></tr></table></body></html>"
        )
        info_dead = fh.parse_allabolag_company_html(html_dead)
        self.assertEqual(fh._nordic_info_to_claim(info_dead, "nordicwind.se", "Nordic Wind", {"SE"})["status"], "not_found")

        # Staleness check on dated Nordic counts.
        old_big = {"name": "Nordic Wind AB", "websites": ["https://nordicwind.se"], "country": "SE", "registry": "allabolag.se", "group_emps": [(2022, (500, None, None), "numEmployees=500")], "entity_emps": []}
        c_old_big = fh._nordic_info_to_claim(old_big, "nordicwind.se", "Nordic Wind", {"SE"}, current_year=2026)
        self.assertEqual((c_old_big["status"], c_old_big["count"], c_old_big["min"], c_old_big["max"]), ("ok", None, 30, fh.MAX_EMPLOYEES))
        old_small = {**old_big, "group_emps": [(2022, (60, None, None), "numEmployees=60")]}
        self.assertEqual(fh._nordic_info_to_claim(old_small, "nordicwind.se", "Nordic Wind", {"SE"}, current_year=2026)["status"], "not_found")

    def test_falls_back_on_403_and_returns_blocked_when_all_blocked(self):
        comp_html = (
            "<html><body><h1>Nordic Wind AB</h1>"
            "<table><tr><th>Anställda</th><td>65</td></tr>"
            "<tr><th>Hemsida</th><td>https://nordicwind.se</td></tr></table></body></html>"
        )
        fetch_fallback, _ = _make_router({
            "allabolag.se": (403, "Just a moment...", {"cf-mitigated": "challenge"}, "https://www.allabolag.se/what/Nordic%20Wind"),
            "proff.se": (429, "", {}, "https://www.proff.se/branschs%C3%B6k?q=Nordic%20Wind"),
            "https://www.bolagsfakta.se/sok/Nordic%20Wind": (200, '<a href="/5561112222-nordic-wind-ab">Nordic Wind AB</a>', {}, "https://www.bolagsfakta.se/sok/Nordic%20Wind"),
            "https://www.bolagsfakta.se/5561112222-nordic-wind-ab": (200, comp_html, {}, "https://www.bolagsfakta.se/5561112222-nordic-wind-ab"),
        })
        c_ok = fh.lookup_nordic_registry("nordicwind.se", "Nordic Wind", countries=("SE",), fetch_fn=fetch_fallback, is_safe_url=lambda u: True)
        self.assertEqual(c_ok["status"], "ok")
        self.assertEqual(c_ok["count"], 65)

        fetch_all_blocked, _ = _make_router({
            "allabolag.se": (403, "", {}, "https://www.allabolag.se/what/Nordic%20Wind"),
            "proff.se": (403, "", {}, "https://www.proff.se/branschs%C3%B6k?q=Nordic%20Wind"),
            "bolagsfakta.se": (403, "", {}, "https://www.bolagsfakta.se/sok/Nordic%20Wind"),
        })
        c_blocked = fh.lookup_nordic_registry("nordicwind.se", "Nordic Wind", countries=("SE",), fetch_fn=fetch_all_blocked, is_safe_url=lambda u: True)
        self.assertEqual(c_blocked["status"], "blocked")


class WikipediaTests(unittest.TestCase):
    def test_parses_nested_infobox_exact_range_floor_under_and_years(self):
        wt_afry = """
        {{Infobox company
        | name = AFRY AB
        | website = {{URL|https://www.afry.com}}
        | num_employees = {{Increase}} {{nowrap|18,500}} ({{as of|2025|lc=y}})<ref>{{cite web|title=AR}}</ref><br>17,900 (2024)
        }}
        """
        c = fh.parse_wikipedia_infobox_headcount(wt_afry, "afry.com", "AFRY", current_year=2026)
        self.assertEqual(c["status"], "ok")
        self.assertEqual(c["count"], 18500)

        wt_range = "{{Infobox company | name = Small Co | website = {{URL|small.io}} | num_employees = 50{{endash}}100 (2025) }}"
        cr = fh.parse_wikipedia_infobox_headcount(wt_range, "small.io", "Small Co", current_year=2026)
        self.assertEqual((cr["count"], cr["min"], cr["max"]), (None, 50, 100))

        wt_floor = "{{Infobox company | name = Big Co | website = https://big.io | num_employees = 500+ (2025) }}"
        cf = fh.parse_wikipedia_infobox_headcount(wt_floor, "big.io", "Big Co", current_year=2026)
        self.assertEqual((cf["count"], cf["min"], cf["max"]), (None, 500, fh.MAX_EMPLOYEES))

        wt_under = "{{Infobox company | name = Tiny Co | website = https://tiny.io | num_employees = <30 (2025) }}"
        cu = fh.parse_wikipedia_infobox_headcount(wt_under, "tiny.io", "Tiny Co", current_year=2026)
        self.assertEqual((cu["count"], cu["min"], cu["max"]), (None, 1, 29))

        wt_sv = "{{Företagsfakta | namn = Solkraft AB | hemsida = https://solkraft.se | antal anställda = 1 200 (2025) }}"
        csv = fh.parse_wikipedia_infobox_headcount(wt_sv, "solkraft.se", "Solkraft", current_year=2026)
        self.assertEqual(csv["count"], 1200)

    def test_rejects_homonym_missing_website_stale_year_and_regional_subcount(self):
        wt_hom = "{{Infobox company | name = Apex Logistics | website = {{URL|https://apexlogistics.com}} | num_employees = 4,000 (2025) }}"
        self.assertEqual(fh.parse_wikipedia_infobox_headcount(wt_hom, "apex.io", "Apex", current_year=2026)["status"], "not_found")

        wt_noweb = "{{Infobox company | name = Apex | num_employees = 4,000 (2025) }}"
        self.assertEqual(fh.parse_wikipedia_infobox_headcount(wt_noweb, "apex.io", "Apex", current_year=2026)["status"], "not_found")

        wt_stale = "{{Infobox company | name = Old Co | website = https://old.io | num_employees = 400 | num_employees_year = 2015 }}"
        self.assertEqual(fh.parse_wikipedia_infobox_headcount(wt_stale, "old.io", "Old Co", current_year=2026)["status"], "not_found")

        wt_small_stale = "{{Infobox company | name = Small Old | website = https://smallold.io | num_employees = 60 (2022) }}"
        self.assertEqual(fh.parse_wikipedia_infobox_headcount(wt_small_stale, "smallold.io", "Small Old", current_year=2026)["status"], "not_found")

        wt_mid_stale = "{{Infobox company | name = Mid Old | website = https://midold.io | num_employees = 450 (2022) }}"
        c_mid_floor = fh.parse_wikipedia_infobox_headcount(wt_mid_stale, "midold.io", "Mid Old", current_year=2026)
        self.assertEqual(c_mid_floor["status"], "ok")
        self.assertEqual((c_mid_floor["min"], c_mid_floor["max"]), (30, fh.MAX_EMPLOYEES))
        self.assertIn("historical (2022)", c_mid_floor["raw_text"])

        wt_large_stale = "{{Infobox company | name = Big Old | website = https://bigold.io | num_employees = 29,000 (2022) }}"
        c_floor = fh.parse_wikipedia_infobox_headcount(wt_large_stale, "bigold.io", "Big Old", current_year=2026)
        self.assertEqual(c_floor["status"], "ok")
        self.assertIsNone(c_floor["count"])
        self.assertEqual((c_floor["min"], c_floor["max"]), (301, fh.MAX_EMPLOYEES))
        self.assertIn("historical (2022)", c_floor["raw_text"])

        wt_engie = "{{Infobox company | name = Engie | website = https://engie.com | num_employees = 96,454 (2022) }}"
        c_engie = fh.parse_wikipedia_infobox_headcount(wt_engie, "engie.com", "Engie", current_year=2026)
        self.assertEqual(c_engie["status"], "ok")
        self.assertEqual((c_engie["min"], c_engie["max"]), (301, fh.MAX_EMPLOYEES))

        wt_reg = "{{Infobox company | name = Global Co | website = https://global.io | num_employees = 120 (US) }}"
        self.assertEqual(fh.parse_wikipedia_infobox_headcount(wt_reg, "global.io", "Global Co", current_year=2026)["status"], "not_found")

        # Mixed regional + worldwide entries must extract the global figure, never the regional one.
        for val in ("450 (2024) in Sweden; 1,200 (2024) worldwide", "450 (2024) in Sweden, 1,200 (2024) worldwide", "1,200 (2024, worldwide)"):
            wt_mix = f"{{{{Infobox company | name = Mix Co | website = https://mix.se | num_employees = {val} }}}}"
            c_mix = fh.parse_wikipedia_infobox_headcount(wt_mix, "mix.se", "Mix Co", current_year=2026)
            self.assertEqual((c_mix["status"], c_mix["count"]), ("ok", 1200), val)

    def test_lookup_wikipedia_skips_disambiguation_and_extracts_verified_article(self):
        search_url = "https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch=AFRY&srlimit=3&format=json&formatversion=2"
        sum_disambig = "https://en.wikipedia.org/api/rest_v1/page/summary/AFRY_(disambiguation)"
        sum_real = "https://en.wikipedia.org/api/rest_v1/page/summary/AFRY"
        rev_real = "https://en.wikipedia.org/w/api.php?action=query&titles=AFRY&prop=revisions&rvprop=content&rvslots=main&format=json&formatversion=2"
        wt = "{{Infobox company | name = AFRY | website = {{URL|https://afry.com}} | num_employees = 19,000 (2025) }}"
        fetch_fn, _ = _make_router({
            search_url: (200, json.dumps({"query": {"search": [{"title": "AFRY (disambiguation)"}, {"title": "AFRY"}]}}), {}, search_url),
            sum_disambig: (200, json.dumps({"type": "disambiguation"}), {}, sum_disambig),
            sum_real: (200, json.dumps({
                "type": "standard",
                "description": "Swedish engineering and design company",
                "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/AFRY"}},
            }), {}, sum_real),
            rev_real: (200, json.dumps({"query": {"pages": [{"revisions": [{"slots": {"main": {"content": wt}}}]}]}}), {}, rev_real),
        })
        claim = fh.lookup_wikipedia("afry.com", "AFRY", fetch_fn=fetch_fn, is_safe_url=lambda u: True, current_year=2026)
        self.assertEqual(claim["status"], "ok")
        self.assertEqual(claim["count"], 19000)
        self.assertEqual(claim["source_url"], "https://en.wikipedia.org/wiki/AFRY")


class SafetyAndIntegrationContractTests(unittest.TestCase):
    def test_ssrf_checks_block_private_mapped_nat64_userinfo_and_bad_ports(self):
        bad_urls = [
            "file:///etc/passwd",
            "ftp://example.com/data",
            "http://user:pass@example.com/",
            "https://example.com:8080/",
            "http://localhost/admin",
            "http://metadata.internal/",
            "http://127.0.0.1/",
            "http://10.0.0.5/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::ffff:127.0.0.1]/",
            "http://[64:ff9b::10.0.0.1]/",
            "https://example.com/path with space",
        ]
        for url in bad_urls:
            self.assertFalse(fh.is_safe_public_url(url, resolve_dns=False), url)

        with patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.2", 0))]):
            self.assertFalse(fh.is_safe_public_url("https://rebind.example.com/", resolve_dns=True))
        with patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]):
            self.assertTrue(fh.is_safe_public_url("https://example.com/", resolve_dns=True))

    def test_redirect_to_private_or_disallowed_host_blocked_and_captcha_detected(self):
        fetch_redir, _ = _make_router({
            "https://en.wikipedia.org/w/api.php": (302, "", {"Location": "http://169.254.169.254/latest/meta-data/"}, "https://en.wikipedia.org/w/api.php"),
        })
        c_redir = fh.lookup_wikipedia("afry.com", "AFRY", fetch_fn=fetch_redir, is_safe_url=lambda u: "169.254" not in u)
        self.assertEqual(c_redir["status"], "blocked")

        # 200 Cloudflare interstitial detected as blocked; harmless contact-form recaptcha allowed.
        self.assertEqual(
            fh._detect_block_or_challenge(200, {}, "<html><head><title>Just a moment...</title></head><body>cf_chl_opt</body></html>")[0],
            "blocked",
        )
        self.assertIsNone(
            fh._detect_block_or_challenge(200, {}, "<html><head><title>About</title></head><body><script src='https://www.google.com/recaptcha/api.js'></script><p>We employ 40 people.</p></body></html>")[0]
        )

    def test_oversized_json_rejected_and_expired_deadline_skips_network(self):
        big = "x" * (fh.MAX_JSON_BYTES + 100)
        fetch_big, calls = _make_router({"en.wikipedia.org": (200, big, {"Content-Type": "application/json"}, "https://en.wikipedia.org/w/api.php")})
        claim = fh.lookup_wikipedia("afry.com", "AFRY", fetch_fn=fetch_big, is_safe_url=lambda u: True)
        self.assertEqual(claim["status"], "error")
        self.assertEqual(claim["raw_text"], "payload_too_large")

        calls.clear()
        res = fh.lookup_free_headcount(
            "afry.com",
            "AFRY",
            countries=("SE",),
            fetch_fn=fetch_big,
            is_safe_url=lambda u: True,
            deadline=time.monotonic() - 1,
            env={},
        )
        self.assertEqual(calls, [])
        self.assertEqual(res["source_statuses"]["wikipedia"], "skipped")

    def test_lookup_free_headcount_preserves_conflicting_sources_and_contract_shape(self):
        search_url = "https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch=Northgrid%20Energy&srlimit=3&format=json&formatversion=2"
        sum_url = "https://en.wikipedia.org/api/rest_v1/page/summary/Northgrid_Energy"
        rev_url = "https://en.wikipedia.org/w/api.php?action=query&titles=Northgrid%20Energy&prop=revisions&rvprop=content&rvslots=main&format=json&formatversion=2"
        wt = "{{Infobox company | name = Northgrid Energy | website = https://northgrid.io | num_employees = 18 (2025) }}"
        fetch_fn, _ = _make_router({
            search_url: (200, json.dumps({"query": {"search": [{"title": "Northgrid Energy"}]}}), {}, search_url),
            sum_url: (200, json.dumps({"type": "standard", "description": "Energy startup"}), {}, sum_url),
            rev_url: (200, json.dumps({"query": {"pages": [{"revisions": [{"slots": {"main": {"content": wt}}}]}]}}), {}, rev_url),
        })
        res = fh.lookup_free_headcount(
            "northgrid.io",
            "Northgrid Energy",
            open_job_titles=[f"Role {i}" for i in range(35)],
            countries=("US",),
            fetch_fn=fetch_fn,
            is_safe_url=lambda u: True,
            env={},
            current_year=2026,
        )
        self.assertEqual(set(res.keys()), {"claims", "headcount_claims", "size_bands", "source_statuses"})
        # Both conflicting signals preserved (18 exact vs (35, 5_000_000) floor); no invented midpoint.
        self.assertEqual(res["headcount_claims"], [18])
        self.assertEqual(res["size_bands"], [(35, fh.MAX_EMPLOYEES)])
        self.assertEqual(res["source_statuses"]["open_role_floor"], "ok")
        self.assertEqual(res["source_statuses"]["wikipedia"], "ok")
        self.assertEqual(res["source_statuses"]["nordic_registry"], "skipped")
        self.assertEqual(res["source_statuses"]["companies_house"], "skipped")
        for c in res["claims"]:
            self.assertEqual(set(c.keys()), {"source", "source_url", "count", "min", "max", "raw_text", "status"})
            self.assertIn(c["status"], fh.VALID_STATUSES)
            self.assertLessEqual(len(c["raw_text"]), fh.MAX_RAW_TEXT_LEN)

    def test_session_path_disables_redirects_streams_closes_and_default_session_trust_env_false(self):
        default_session = fh._build_safe_session()
        try:
            self.assertFalse(default_session.trust_env)
        finally:
            default_session.close()

        class _FakeResp:
            def __init__(self, status_code, text, headers):
                self.status_code = status_code
                self.text = text
                self.headers = headers
                self.closed = False

            def close(self):
                self.closed = True

        resp = _FakeResp(403, "blocked", {"Content-Type": "text/html"})
        seen = {}

        class _FakeSession:
            def get(self, url, **kwargs):
                seen["url"] = url
                seen["kwargs"] = kwargs
                return resp

        st, _, _, detail = fh._http_fetch(
            "https://en.wikipedia.org/w/api.php",
            session=_FakeSession(),
            is_safe_url=lambda u: True,
            expect_json=True,
            allowed_hosts=fh.WIKI_ALLOWED_HOSTS,
        )
        self.assertEqual((st, detail), ("blocked", "http_403"))
        self.assertFalse(seen["kwargs"]["allow_redirects"])
        self.assertTrue(seen["kwargs"]["stream"])
        self.assertTrue(resp.closed)

    def test_cross_origin_redirect_strips_auth_and_closes_intermediate_response(self):
        doc_url = "https://document-api.company-information.service.gov.uk/document/doc1/content"
        s3_url = "https://document-api-live.s3.eu-west-2.amazonaws.com/signed.xhtml"
        # fetch_fn path (Companies House -> S3 redirect).
        fetch_fn, calls = _make_router({
            doc_url: (302, "", {"Location": s3_url}, doc_url),
            s3_url: (200, "<html></html>", {"Content-Type": "application/xhtml+xml"}, s3_url),
        })
        st, _, final_url, _ = fh._http_fetch(
            doc_url,
            fetch_fn=fetch_fn,
            is_safe_url=lambda u: True,
            headers={"Authorization": "Basic SECRET", "Cookie": "sid=1"},
            allowed_hosts=fh.CH_ALLOWED_HOSTS,
            extra_host_re=fh._CH_DOC_REDIRECT_HOST_RE,
        )
        self.assertEqual((st, final_url), ("ok", s3_url))
        self.assertEqual(calls[0]["headers"]["Authorization"], "Basic SECRET")
        self.assertNotIn("Authorization", calls[1]["headers"])
        self.assertNotIn("Cookie", calls[1]["headers"])

        # session path closes intermediate 302 response and strips auth on https->http downgrade.
        class _FakeResp:
            def __init__(self, code, headers, text=""):
                self.status_code = code
                self.headers = headers
                self.text = text
                self.closed = False

            def close(self):
                self.closed = True

        r1 = _FakeResp(302, {"Location": "http://document-api.company-information.service.gov.uk/document/doc1/content"})
        r2 = _FakeResp(200, {"Content-Type": "text/html"}, "<html>ok</html>")
        seen_headers = []

        class _FakeSession:
            def __init__(self):
                self.resps = [r1, r2]

            def get(self, url, **kwargs):
                seen_headers.append(dict(kwargs["headers"]))
                return self.resps.pop(0)

        st2, _, _, _ = fh._http_fetch(
            doc_url,
            session=_FakeSession(),
            is_safe_url=lambda u: True,
            headers={"Authorization": "Basic SECRET"},
            allowed_hosts=fh.CH_ALLOWED_HOSTS,
        )
        self.assertEqual(st2, "ok")
        self.assertTrue(r1.closed)
        self.assertTrue(r2.closed)
        self.assertIn("Authorization", seen_headers[0])
        self.assertNotIn("Authorization", seen_headers[1])

    def test_respect_country_filters_gates_explicit_sources_and_sec_negative_cache(self):
        fetch_fn, calls = _make_router({})
        ext_res = fh.lookup_free_headcount(
            "acme.in",
            "Acme India",
            countries=("IN",),
            fetch_fn=fetch_fn,
            is_safe_url=lambda u: True,
            sources=("open_role_floor", "companies_house", "nordic_registry", "wikipedia"),
            respect_country_filters=True,
        )
        self.assertEqual(ext_res["source_statuses"]["companies_house"], "skipped")
        self.assertEqual(ext_res["source_statuses"]["nordic_registry"], "skipped")
        self.assertFalse(any("allabolag" in c["url"] or "proff" in c["url"] or "bolagsfakta" in c["url"] for c in calls))
        self.assertFalse(any("company-information.service.gov.uk" in c["url"] for c in calls))

        calls.clear()
        sec_res = fh.lookup_free_headcount(
            "acme.de",
            "Acme GmbH",
            countries=("DE",),
            fetch_fn=fetch_fn,
            is_safe_url=lambda u: True,
            sources=("sec_edgar",),
            respect_country_filters=True,
            sec_tickers_cache={},
        )
        self.assertEqual(sec_res["source_statuses"]["sec_edgar"], "skipped")
        self.assertEqual(calls, [])

        # Deadline skip must NOT poison sec_tickers_cache.
        skip_cache = {}
        fh.lookup_free_headcount(
            "acme.com",
            "Acme US",
            countries=("US",),
            fetch_fn=fetch_fn,
            is_safe_url=lambda u: True,
            sources=("sec_edgar",),
            respect_country_filters=True,
            sec_tickers_cache=skip_cache,
            deadline=time.monotonic() - 1,
        )
        self.assertNotIn("error", skip_cache)

        # HTTP 403/429 failure caches negative sentinel so 5 US domains only fetch tickers once.
        sec_calls = []

        def _sec_fail(url, *, headers=None, timeout=None, max_bytes=None):
            sec_calls.append(url)
            return (403, "forbidden", {}, url)

        fail_cache = {}
        statuses = []
        for idx in range(5):
            r = fh.lookup_free_headcount(
                f"us{idx}.com",
                f"US Corp {idx}",
                countries=("US",),
                fetch_fn=_sec_fail,
                is_safe_url=lambda u: True,
                sources=("sec_edgar",),
                respect_country_filters=True,
                sec_tickers_cache=fail_cache,
            )
            statuses.append(r["source_statuses"]["sec_edgar"])
        self.assertEqual(statuses, ["blocked"] * 5)
        self.assertEqual(len(sec_calls), 1)
        self.assertIn("error", fail_cache)

        # Once sec_tickers_cache["data"] is already loaded, non-US domains (e.g. 20-F foreign
        # issuers or US public companies hiring in India) check it in memory with 0 ticker HTTP calls.
        cached_sec_calls = []

        def _sec_cached_fetch(url, *, headers=None, timeout=None, max_bytes=None):
            cached_sec_calls.append(url)
            if "submissions/CIK0001850000" in url:
                return (
                    200,
                    json.dumps({
                        "cik": "0001850000",
                        "name": "Nextracker Inc.",
                        "website": "https://www.nextracker.com",
                        "addresses": {"business": {"stateOrCountry": "CA"}},
                        "filings": {"recent": {
                            "form": ["10-K"],
                            "accessionNumber": ["0001850000-26-000010"],
                            "filingDate": ["2026-05-01"],
                            "primaryDocument": ["nxt-2026.htm"],
                        }},
                    }),
                    {"Content-Type": "application/json"},
                    url,
                )
            if "nxt-2026.htm" in url:
                return (200, "Human Capital. We had 1,450 full-time employees as of March 31, 2026.", {}, url)
            return (404, "", {}, url)

        warm_cache = {"data": {"0": {"cik_str": 1850000, "ticker": "NXT", "title": "Nextracker Inc."}}}
        nxt_res = fh.lookup_free_headcount(
            "nextracker.com",
            "Nextracker",
            countries=("IN",),
            fetch_fn=_sec_cached_fetch,
            is_safe_url=lambda u: True,
            sources=("sec_edgar",),
            respect_country_filters=True,
            sec_tickers_cache=warm_cache,
            current_year=2026,
        )
        self.assertEqual(nxt_res["source_statuses"]["sec_edgar"], "ok")
        self.assertEqual(nxt_res["headcount_claims"], [1450])
        self.assertFalse(any("company_tickers.json" in u for u in cached_sec_calls))

        # Non-matching foreign private company incurs 0 HTTP calls when tickers are cached.
        cached_sec_calls.clear()
        miss_res = fh.lookup_free_headcount(
            "private-solar.in",
            "Private Solar",
            countries=("IN",),
            fetch_fn=_sec_cached_fetch,
            is_safe_url=lambda u: True,
            sources=("sec_edgar",),
            respect_country_filters=True,
            sec_tickers_cache=warm_cache,
            current_year=2026,
        )
        self.assertEqual(miss_res["source_statuses"]["sec_edgar"], "not_found")
        self.assertEqual(cached_sec_calls, [])

    def test_country_normalization_ixbrl_scale_and_single_word_uk_match(self):
        self.assertEqual(fh._normalize_country("Germany (Hybrid)"), "DE")
        self.assertEqual(fh._normalize_country("Sweden - Remote"), "SE")
        self.assertEqual(fh._normalize_country("TX"), "US")
        self.assertEqual(fh._normalize_country("NY"), "US")
        self.assertEqual(fh._normalize_country("IN"), "IN")

        scaled_ixbrl = "<ix:nonFraction name='core:AverageNumberEmployeesDuringPeriod' scale='3' contextRef='FY2025'>25</ix:nonFraction>"
        claim = fh.parse_ixbrl_or_accounts_headcount(scaled_ixbrl, source_url="https://example.uk")
        self.assertEqual(claim["count"], 25000)

        match, st, _ = fh._select_ch_match(
            [{"company_number": "12345678", "title": "SUNAMP LIMITED", "company_status": "active", "address": {"country": "United Kingdom"}}],
            "sunamp.co.uk", "Sunamp", ("GB",),
        )
        self.assertEqual(st, "ok")
        self.assertEqual(match[0], "12345678")


if __name__ == "__main__":
    unittest.main()
