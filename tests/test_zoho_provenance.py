"""Unit tests for Zoho Sheet headcount provenance formatting and discovery loading."""

import io
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

import zoho_sync as zs


def _raw_job(**overrides):
    row = {
        "source_table": "jobs",
        "job_id": 101,
        "contact_index": 1,
        "company_name": "Acme Corp",
        "domain": "acme.com",
        "title": "Backend Engineer",
        "employee_count": None,
        "employee_min": 18000,
        "employee_max": 19000,
        "headcount_source": "reported_range",
        "target_role": "hiring_manager",
        "match_status": "missing_headcount",
        "match_evidence": "Team page match",
    }
    row.update(overrides)
    return row


class _FakeQuery:
    def __init__(self, rows=None, error=None):
        self._rows = list(rows or [])
        self._error = error
        self._start = 0
        self._end = len(self._rows)

    def select(self, _fields):
        return self

    def order(self, _field):
        return self

    def range(self, start, end):
        self._start = start
        self._end = end
        return self

    def execute(self):
        if self._error is not None:
            raise self._error
        return SimpleNamespace(data=self._rows[self._start : self._end + 1])


class _FakeDB:
    def __init__(self, tables):
        self._tables = tables

    def table(self, name):
        entry = self._tables[name]
        if isinstance(entry, Exception):
            return _FakeQuery(error=entry)
        return _FakeQuery(rows=entry)


class ZohoProvenanceTests(unittest.TestCase):
    def test_prepare_job_rows_without_discoveries_preserves_legacy_prefix(self):
        row = _raw_job(headcount_source="apollo", employee_count=42)
        prepared = zs._prepare_job_rows([row], "2026-12-30T13:00:00+00:00")[0]
        self.assertEqual(prepared["evidence"], "Headcount [apollo] Team page match")

    def test_reported_range_multi_source_breakdown_deduped_and_sorted(self):
        disc = {
            "acme.com": {
                "headcount_claims": {
                    "site_text": [18000, 18000],
                    "nordic_registry": [19000],
                },
                "headcount_evidence": {
                    "nordic_registry": [
                        {"count": 19000, "min": None, "max": None, "url": None, "raw_text": "19 000"}
                    ],
                },
            }
        }
        prepared = zs._prepare_job_rows(
            [_raw_job(headcount_source="reported_range")],
            "2026-12-30T13:00:00+00:00",
            discoveries=disc,
        )[0]
        self.assertEqual(
            prepared["evidence"],
            "Headcount [reported_range: nordic_registry=19000, site_text=18000] Team page match",
        )

    def test_conflict_breakdown_shows_sources(self):
        disc = {
            "acme.com": {
                "headcount_claims": {"site_text": [12], "apollo": [150]},
            }
        }
        prepared = zs._prepare_job_rows(
            [_raw_job(headcount_source="conflict", match_evidence="")],
            "2026-12-30T13:00:00+00:00",
            discoveries=disc,
        )[0]
        self.assertEqual(
            prepared["evidence"],
            "Headcount [conflict: apollo=150, site_text=12]",
        )

    def test_site_and_listing_bands_compact_formatting(self):
        site_row = _raw_job(headcount_source="site_range", match_evidence="")
        site_disc = {"acme.com": {"site_bands": [[10, 20]]}}
        self.assertEqual(
            zs._prepare_job_rows([site_row], "2026-12-30T13:00:00+00:00", discoveries=site_disc)[0]["evidence"],
            "Headcount [site_range: site=10-20]",
        )

        listing_row = _raw_job(headcount_source="listing_range", match_evidence="")
        listing_disc = {"acme.com": {"listing_bands": [[30, 5_000_000]]}}
        self.assertEqual(
            zs._prepare_job_rows([listing_row], "2026-12-30T13:00:00+00:00", discoveries=listing_disc)[0]["evidence"],
            "Headcount [listing_range: listing=30+]",
        )

    def test_reported_range_dedupes_band_already_in_headcount_evidence(self):
        disc = {
            "acme.com": {
                "reported_bands": [[30, 5_000_000]],
                "headcount_evidence": {
                    "wikidata": [{"count": None, "min": 30, "max": 5_000_000, "url": None, "raw_text": "2021: 250"}],
                },
            }
        }
        prepared = zs._prepare_job_rows(
            [_raw_job(headcount_source="reported_range", match_evidence="")],
            "2026-12-30T13:00:00+00:00",
            discoveries=disc,
        )[0]
        self.assertEqual(prepared["evidence"], "Headcount [reported_range: wikidata=30+]")

    def test_exact_source_appends_valid_url_and_rejects_invalid_urls(self):
        row = _raw_job(headcount_source="sec_edgar", employee_count=4200, match_evidence="")
        valid_disc = {
            "acme.com": {
                "headcount_evidence": {
                    "sec_edgar": [
                        {"count": 4200, "url": "https://www.sec.gov/Archives/edgar/data/1/10k.htm"}
                    ]
                }
            }
        }
        prepared = zs._prepare_job_rows([row], "2026-12-30T13:00:00+00:00", discoveries=valid_disc)[0]
        self.assertEqual(
            prepared["evidence"],
            "Headcount [sec_edgar · https://www.sec.gov/Archives/edgar/data/1/10k.htm]",
        )

        for bad_url in (
            "javascript:alert(1)",
            "ftp://example.com/file",
            "https://user:pass@example.com/x",
            "https://example.com/a\nb",
            "https://example.com/" + "a" * 200,
        ):
            with self.subTest(bad_url=bad_url):
                bad_disc = {"acme.com": {"headcount_evidence": {"sec_edgar": [{"count": 4200, "url": bad_url}]}}}
                res = zs._prepare_job_rows([row], "2026-12-30T13:00:00+00:00", discoveries=bad_disc)[0]
                self.assertEqual(res["evidence"], "Headcount [sec_edgar]")

    def test_length_and_source_count_caps(self):
        claims = {f"source_{i}": [100 + i] for i in range(8)}
        prefix = zs._format_headcount_evidence("conflict", {"headcount_claims": claims})
        self.assertLessEqual(len(prefix), 180)
        self.assertIn("+3]", prefix)
        self.assertIn("source_0=100", prefix)

        long_claims = {f"very_long_registry_source_name_{i}_with_detail": [100000 + i] for i in range(6)}
        long_prefix = zs._format_headcount_evidence("reported_range", {"headcount_claims": long_claims})
        self.assertLessEqual(len(long_prefix), 180)
        self.assertTrue(long_prefix.endswith("]"))
        self.assertIn("+", long_prefix)

    def test_formula_safety_in_mapped_evidence_cell(self):
        row = _raw_job(headcount_source="", match_evidence="=HYPERLINK(\"http://evil\")")
        prepared = zs._prepare_job_rows([row], "2026-12-30T13:00:00+00:00")[0]
        mapped = zs.map_job_to_sheet_row(prepared)
        self.assertTrue(mapped["Evidence"].startswith("'="))

        row_src = _raw_job(headcount_source="=1+1", match_evidence="")
        prepared_src = zs._prepare_job_rows([row_src], "2026-12-30T13:00:00+00:00")[0]
        mapped_src = zs.map_job_to_sheet_row(prepared_src)
        self.assertTrue(mapped_src["Evidence"].startswith("Headcount [=1+1]"))

    def test_fetch_company_discoveries_paginates_and_fails_soft(self):
        db = _FakeDB({
            "company_contacts": [
                {"domain": "Acme.COM", "discovery": {"headcount_claims": {"apollo": [10]}}},
                {"domain": "beta.io", "discovery": None},
                {"domain": "gamma.se", "discovery": {"site_bands": [[30, 50]]}},
            ]
        })
        result = zs.fetch_company_discoveries(db, page_size=2)
        self.assertEqual(
            result,
            {
                "acme.com": {"headcount_claims": {"apollo": [10]}},
                "gamma.se": {"site_bands": [[30, 50]]},
            },
        )

        broken_db = _FakeDB({"company_contacts": RuntimeError("column missing")})
        stderr = io.StringIO()
        with patch.object(zs, "retry_call", side_effect=lambda fn: fn()), redirect_stderr(stderr):
            res = zs.fetch_company_discoveries(broken_db)
        self.assertEqual(res, {})
        self.assertIn("Warning:", stderr.getvalue())
        self.assertIn("RuntimeError", stderr.getvalue())

    def test_sync_jobs_to_zoho_uses_discoveries_and_keeps_27_headers(self):
        self.assertEqual(len(zs.JOB_SHEET_COLUMNS), 27)
        self.assertEqual(zs.JOB_SHEET_COLUMNS[21], ("Evidence", "evidence"))
        env = {
            "ZOHO_CLIENT_ID": "id",
            "ZOHO_CLIENT_SECRET": "sec",
            "ZOHO_REFRESH_TOKEN": "tok",
            "ZOHO_WORKBOOK_ID": "wb",
        }
        added = []

        class _FakeClient:
            token_refreshes = 0

            def list_worksheets(self):
                return ["Job Outreach"]

            def fetch_headers(self, end_column=None):
                return [label for label, _ in zs.JOB_SHEET_COLUMNS]

            def fetch_existing_records(self, key_column="Job Key"):
                return {}

            def add_records(self, rows):
                added.extend(rows)

            def update_records(self, rows):
                pass

        db_ok = _FakeDB({
            "v_job_outreach_contacts": [_raw_job(headcount_source="reported_range")],
            "company_contacts": [
                {
                    "domain": "acme.com",
                    "discovery": {"headcount_claims": {"nordic_registry": [19000], "site_text": [18000]}},
                }
            ],
        })
        summary_ok = zs.sync_jobs_to_zoho(db=db_ok, client=_FakeClient(), env=env)
        self.assertEqual(summary_ok["rows_synced"], 1)
        self.assertEqual(
            added[0]["Evidence"],
            "Headcount [reported_range: nordic_registry=19000, site_text=18000] Team page match",
        )

        db_err = _FakeDB({
            "v_job_outreach_contacts": [_raw_job(headcount_source="reported_range")],
            "company_contacts": RuntimeError("unavailable"),
        })
        stderr = io.StringIO()
        with patch.object(zs, "retry_call", side_effect=lambda fn: fn()), redirect_stderr(stderr):
            summary = zs.sync_jobs_to_zoho(db=db_err, dry_run=True, env=env)
        self.assertEqual(summary["pending_rows"], 1)
        self.assertIn("Warning:", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
