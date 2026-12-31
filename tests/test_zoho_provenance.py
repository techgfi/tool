"""Unit tests for Zoho Sheet headcount provenance formatting and discovery loading."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

import enrichment_report as er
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
    def __init__(self, rows=None, error=None, in_calls=None):
        self._rows = list(rows or [])
        self._error = error
        self._in_calls = in_calls
        self._start = 0
        self._end = len(self._rows)

    def select(self, _fields):
        return self

    def in_(self, field, values):
        vals = list(values)
        if self._in_calls is not None:
            self._in_calls.append((field, vals))
        allowed = set(vals)
        self._rows = [r for r in self._rows if r.get(field) in allowed]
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
        self.in_calls = []

    def table(self, name):
        entry = self._tables[name]
        if isinstance(entry, Exception):
            return _FakeQuery(error=entry, in_calls=self.in_calls)
        return _FakeQuery(rows=entry, in_calls=self.in_calls)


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
            "Headcount [conflict (<30 vs 30+): apollo=150, site_text=12]",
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
                "listing_bands": [[30, 5_000_000]],
                "site_bands": [[10, 20]],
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
        self.assertEqual(
            prepared["evidence"],
            "Headcount [reported_range: listing=30+, site=10-20, wikidata=30+]",
        )
        site_only_ev = {
            "acme.com": {
                "reported_bands": [[30, 5_000_000]],
                "headcount_evidence": {
                    "site_text": [{"count": None, "min": 30, "max": 5_000_000, "url": None, "raw_text": None}],
                },
            }
        }
        self.assertEqual(
            zs._prepare_job_rows(
                [_raw_job(headcount_source="reported_range", match_evidence="")],
                "2026-12-30T13:00:00+00:00",
                discoveries=site_only_ev,
            )[0]["evidence"],
            "Headcount [reported_range: reported=30+, site_text=30+]",
        )

    def test_conflict_straddles_30_prioritizes_outliers_and_preserves_value(self):
        disc = {
            "acme.com": {
                "headcount_claims": {
                    "job_description": [12],
                    "nordic_registry": [19000],
                    "alpha_mid": [200],
                    "beta_mid": [300],
                    "gamma_mid": [400],
                    "delta_mid": [500],
                    "epsilon_mid": [600],
                },
                "headcount_evidence": {
                    "job_description": [{"count": 12, "raw_text": "noisy scraped snippet"}],
                },
            }
        }
        ev = zs._format_headcount_evidence("conflict", disc["acme.com"])
        self.assertLessEqual(len(ev), 180)
        self.assertTrue(ev.startswith("Headcount [conflict (<30 vs 30+): "))
        self.assertIn("nordic_registry=19000", ev)
        self.assertIn("job_description=12", ev)
        self.assertTrue(ev.endswith("+2]"))
        self.assertNotIn("noisy scraped snippet", ev)

        same_side = zs._format_headcount_evidence("conflict", {"headcount_claims": {"a": [100], "b": [500]}})
        self.assertEqual(same_side, "Headcount [conflict: a=100, b=500]")

        huge_key = "x" * 220
        trimmed = zs._format_headcount_evidence("conflict", {"headcount_claims": {huge_key: [42]}})
        self.assertLessEqual(len(trimmed), 180)
        self.assertIn("=42]", trimmed)

    def test_exact_source_short_raw_text_note_safe(self):
        row = _raw_job(headcount_source="wikidata", employee_count=120, match_evidence="")
        disc = {
            "acme.com": {
                "headcount_evidence": {
                    "wikidata": [
                        {
                            "count": 120,
                            "url": "https://www.wikidata.org/wiki/Q123",
                            "raw_text": "P1128=120 (2024)",
                        }
                    ]
                }
            }
        }
        self.assertEqual(
            zs._prepare_job_rows([row], "2026-12-30T13:00:00+00:00", discoveries=disc)[0]["evidence"],
            "Headcount [wikidata · https://www.wikidata.org/wiki/Q123 (2024)]",
        )
        for bad_note in ("=HYPERLINK('bad')", "user@acme.com", "tag [foo]", "break]here"):
            with self.subTest(bad_note=bad_note):
                unsafe = {
                    "acme.com": {
                        "headcount_evidence": {
                            "wikidata": [{"count": 120, "url": None, "raw_text": bad_note}]
                        }
                    }
                }
                self.assertEqual(
                    zs._prepare_job_rows([row], "2026-12-30T13:00:00+00:00", discoveries=unsafe)[0]["evidence"],
                    "Headcount [wikidata]",
                )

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

    def test_fetch_company_context_merges_verdicts_invalid_wins_and_fails_soft(self):
        db = _FakeDB({
            "company_contacts": [
                {
                    "domain": "Acme.COM",
                    "discovery": {"checks": {"a@acme.com": "verified", "b@acme.com": "verified", "c@acme.com": "mx_valid"}},
                    "primary_email": "b@acme.com",
                    "primary_email_verified": "invalid",
                    "alt_contacts": [
                        {"email": "d@acme.com", "email_status": "verified"},
                        {"email": "e@acme.com", "verified": "invalid"},
                        {"email": "f@acme.com", "email_status": "unverified"},
                    ],
                }
            ]
        })
        discoveries, statuses = zs.fetch_company_context(db)
        self.assertIn("acme.com", discoveries)
        self.assertEqual(
            statuses["acme.com"],
            {
                "a@acme.com": "verified",
                "b@acme.com": "invalid",
                "d@acme.com": "verified",
                "e@acme.com": "invalid",
            },
        )
        broken_db = _FakeDB({"company_contacts": RuntimeError("secret@acme.com boom")})
        stderr = io.StringIO()
        with patch.object(zs, "retry_call", side_effect=lambda fn: fn()), redirect_stderr(stderr):
            self.assertEqual(zs.fetch_company_context(broken_db), ({}, {}))
        self.assertNotIn("secret@acme.com", stderr.getvalue())

    def test_review_email_overlay_and_sort_order(self):
        statuses = {
            "acme.com": {
                "dept_ok@acme.com": "verified",
                "bad@acme.com": "invalid",
                "lead_ok@acme.com": "verified",
            }
        }
        rows = [
            _raw_job(
                job_id=1, employee_count=200, headcount_source="apollo",
                match_status="department_lead", email_status="unknown",
                review_email="dept_unk@acme.com", published_at="2026-12-30", match_evidence="Eng lead",
            ),
            _raw_job(
                job_id=2, employee_count=200, headcount_source="apollo",
                match_status="department_lead", email_status="unknown",
                review_email="dept_ok@acme.com", published_at="2026-12-01", match_evidence="Sales lead",
            ),
            _raw_job(
                job_id=3, employee_count=200, headcount_source="apollo",
                match_status="job_lead", email_status="mx_valid",
                review_email="lead_mx@acme.com", published_at="2026-12-05", match_evidence="JD lead",
            ),
            _raw_job(
                job_id=4, employee_count=200, headcount_source="apollo",
                match_status="job_lead", email_status="unknown",
                review_email="lead_ok@acme.com", published_at="2026-12-01", match_evidence="JD lead",
            ),
            _raw_job(
                job_id=5, employee_count=200, headcount_source="apollo",
                match_status="department_lead", email_status="unknown",
                review_email="bad@acme.com", published_at="2026-12-30", match_evidence="Bad",
            ),
            _raw_job(
                job_id=6, employee_count=None, headcount_source="conflict",
                match_status="missing_headcount", published_at="2026-12-01", match_evidence="Conflict",
            ),
            _raw_job(
                job_id=7, employee_count=200, headcount_source="apollo",
                match_status="department_lead", email_status="unknown",
                review_email="dept_ok@acme.com", outreach_restricted=True, published_at="2026-12-20",
            ),
        ]
        # Exclude job 7 from triggering cross-job restriction on dept_ok@acme.com in this test.
        rows[6]["review_email"] = "restricted_ok@acme.com"
        statuses["acme.com"]["restricted_ok@acme.com"] = "verified"
        prepared = zs._prepare_job_rows(rows, "2026-12-30T13:00:00+00:00", email_statuses=statuses)
        by_id = {r["job_key"]: r for r in prepared}

        # Check role verified dept lead stays honest (never promoted to Target Email / Verified).
        dept = by_id["jobs/2"]
        self.assertEqual(dept["queue"], "Check role")
        self.assertEqual(dept["best_email"], "")
        self.assertEqual(dept["review_email"], "dept_ok@acme.com")
        self.assertEqual(dept["email_status"], "verified")
        self.assertEqual(dept["confidence"], "low")
        self.assertTrue(dept["evidence"].startswith("[Verified mailbox — role unconfirmed] "))

        # Invalid verdict moves review row to Needs research.
        self.assertEqual(by_id["jobs/5"]["queue"], "Needs research")
        self.assertEqual(by_id["jobs/5"]["email_status"], "invalid")

        # Restricted stays Restricted.
        self.assertEqual(by_id["jobs/7"]["queue"], "Restricted")

        # Sort order inside Check role: job_lead(verified) -> job_lead(mx_valid) -> dept(verified) -> dept(unknown).
        check_role_keys = [r["job_key"] for r in prepared if r["queue"] == "Check role"]
        self.assertEqual(check_role_keys, ["jobs/4", "jobs/3", "jobs/2", "jobs/1"])

        # Inside Needs research: conflict sorts ahead of newer non-conflict rows.
        research_keys = [r["job_key"] for r in prepared if r["queue"] == "Needs research"]
        self.assertEqual(research_keys[0], "jobs/6")

    def test_sync_jobs_to_zoho_reports_verified_review_and_conflict_counts(self):
        env = {
            "ZOHO_CLIENT_ID": "id",
            "ZOHO_CLIENT_SECRET": "sec",
            "ZOHO_REFRESH_TOKEN": "tok",
            "ZOHO_WORKBOOK_ID": "wb",
        }
        db = _FakeDB({
            "v_job_outreach_contacts": [
                _raw_job(
                    job_id=1, employee_count=200, headcount_source="apollo",
                    match_status="department_lead", email_status="unknown",
                    review_email="vp@acme.com",
                ),
                _raw_job(
                    job_id=2, employee_count=200, headcount_source="apollo",
                    match_status="department_lead", email_status="unknown",
                    review_email="vp@acme.com",
                ),
                _raw_job(
                    job_id=3, employee_count=None, headcount_source="conflict",
                    match_status="missing_headcount",
                ),
            ],
            "company_contacts": [
                {
                    "domain": "acme.com",
                    "discovery": {"checks": {"vp@acme.com": "verified"}},
                    "primary_email": "vp@acme.com",
                    "primary_email_verified": "verified",
                    "alt_contacts": [],
                }
            ],
        })
        summary = zs.sync_jobs_to_zoho(db=db, dry_run=True, env=env)
        self.assertEqual(summary["verified_review_emails"], 1)
        self.assertEqual(summary["conflict_rows"], 1)

    def test_enrichment_report_aliases_diagnostics_and_job_mode_intro(self):
        self.assertEqual(er._normalize_source("jd_named_manager"), "jd_consensus")
        rows = [
            {
                "source_table": "jobs",
                "job_id": "1",
                "domain": "acme.com",
                "company_name": "Acme",
                "employee_count": "200",
                "target_role": "hiring_manager",
                "match_status": "department_lead",
                "review_email": "vp@acme.com",
                "primary_email_verified": "verified",
                "headcount_source": "apollo",
                "mx_valid": "True",
            },
            {
                "source_table": "jobs",
                "job_id": "2",
                "domain": "beta.com",
                "company_name": "Beta",
                "employee_count": "",
                "target_role": "unknown",
                "match_status": "missing_headcount",
                "headcount_source": "conflict",
                "mx_valid": "True",
            },
        ]
        summary = {
            "dry_run": False,
            "companies_processed": 92,
            "headcount_sources": {"conflict": 1, "apollo": 36},
            "review_email_checks": {"verified": 3},
            "free_headcount_hits": 14,
            "wikidata_hits": 42,
            "spa_cms_hits": 45,
            "web_discovery_hits": 0,
            "hunter_verifications": 0,
            "credits_by_endpoint": {"hunter:domain-search": 50.0},
            "priority": {
                "tier_counts": {"P7_dept_lead_review": 32},
                "email_status_counts": {"verified": 24},
            },
        }
        html_doc = er.build_report_html(rows, summary=summary)
        for token in (
            "1 verified in review (role unconfirmed)",
            "1 headcount-conflict rows.",
            "Headcount conflicts",
            "Verified review emails",
            "Hunter email-verifier checks",
            "hunter:domain-search",
            "P7_dept_lead_review",
            "14/92",
        ):
            self.assertIn(token, html_doc)

    def test_workflow_yaml_valid_and_has_zero_pii_summary_fields(self):
        wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "contact-enrichment.yml"
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        # PyYAML 1.1 loads top-level 'on:' as boolean True.
        on_section = wf.get("on") or wf.get(True)
        inputs = on_section["workflow_dispatch"]["inputs"]
        self.assertIs(inputs["skip_paid"]["default"], False)
        self.assertEqual(inputs["llm_max_calls"]["default"], "50")
        steps = wf["jobs"]["enrich"]["steps"]
        run_step = next(s for s in steps if s.get("name") == "Run contact enrichment")
        self.assertEqual(run_step["env"]["APOLLO_MAX_ORG_ENRICH"], "10")
        self.assertIn("--llm-max-calls", run_step["run"])
        self.assertIn("LLM_MAX_CALLS", run_step["run"])
        summary_step = next(s for s in steps if s.get("name") == "Write job summary")
        run_script = summary_step["run"]
        py_src = run_script.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        code = compile(py_src, "contact-enrichment-summary.py", "exec")
        for key in (
            "Hunter email-verifier checks (cached)",
            "credits_by_endpoint",
            "review_email_checks",
            "restricted_review_emails",
            "job_queues_expanded",
            "tier_counts",
            "email_status_counts",
            "verified_review_emails",
            "conflict_rows",
            "email_verified",
            "size_buckets",
            "jd_email_funnel",
            "headcount_miss_reasons",
            "free_headcount_statuses",
            "web_discovery_statuses",
            "llm_status",
        ):
            self.assertIn(key, py_src)

        def _render(summary_payload):
            with tempfile.TemporaryDirectory() as td:
                art = Path(td) / "artifacts"
                art.mkdir()
                (art / "summary.json").write_text(json.dumps(summary_payload), encoding="utf-8")
                out = Path(td) / "step_summary.md"
                old_cwd = os.getcwd()
                with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(out)}):
                    try:
                        os.chdir(td)
                        exec(code, {})
                    finally:
                        os.chdir(old_cwd)
                return out.read_text(encoding="utf-8")

        full_md = _render({
            "dry_run": False,
            "companies_processed": 92,
            "jd_email_funnel": {"recruiter_or_hr": 120, "missing_headcount": 40, "matched": 26},
            "headcount_miss_reasons": {"no_registry_match": 21, "ambiguous_band": 10},
            "free_headcount_statuses": {f"src_{i}:not_found": i + 1 for i in range(15)},
            "web_discovery_statuses": {f"web_{i}:blocked": i + 1 for i in range(14)},
            "llm_status": {"site:openai/gpt-oss-20b:ok": 12, "jd:openai/gpt-oss-20b:empty": 8},
        })
        for token in (
            "| JD email funnel | matched: 26, missing_headcount: 40, recruiter_or_hr: 120 |",
            "| Headcount miss reasons | ambiguous_band: 10, no_registry_match: 21 |",
            "| LLM status | jd:openai/gpt-oss-20b:empty: 8, site:openai/gpt-oss-20b:ok: 12 |",
            "src_14:not_found: 15",
            "(+3 more)",
            "web_13:blocked: 14",
            "(+2 more)",
        ):
            self.assertIn(token, full_md)
        self.assertNotIn("src_0:not_found", full_md)
        self.assertNotIn("web_0:blocked", full_md)
        self.assertNotIn("@", full_md)

        minimal_md = _render({"dry_run": True, "companies_processed": 0})
        for absent in ("JD email funnel", "Headcount miss reasons", "Free headcount statuses", "Web discovery statuses", "LLM status"):
            self.assertNotIn(absent, minimal_md)

    def test_priority_people_dedupe_overlay_safety_and_stale_handling(self):
        self.assertEqual(len(zs.PRIORITY_ZOHO_COLUMNS), 27)
        self.assertTrue(zs.parse_args(["--mode", "jobs", "--include-priority"]).include_priority)
        env = {
            "ZOHO_CLIENT_ID": "id",
            "ZOHO_CLIENT_SECRET": "sec",
            "ZOHO_REFRESH_TOKEN": "tok",
            "ZOHO_WORKBOOK_ID": "wb",
        }
        # Worksheet-name collision guard (against Job Outreach and Contacts, case-insensitive).
        with self.assertRaises(ValueError):
            zs.sync_jobs_to_zoho(
                db=_FakeDB({"v_job_outreach_contacts": [], "company_contacts": []}),
                dry_run=True,
                env={**env, "ZOHO_PRIORITY_WORKSHEET_NAME": "job outreach"},
                include_priority=True,
            )
        with self.assertRaises(ValueError):
            zs.sync_jobs_to_zoho(
                db=_FakeDB({"v_job_outreach_contacts": [], "company_contacts": []}),
                dry_run=True,
                env={**env, "ZOHO_PRIORITY_WORKSHEET_NAME": "CONTACTS"},
                include_priority=True,
            )

        query_counts = {"v_job_outreach_contacts": 0, "company_contacts": 0}

        class _CountingDB(_FakeDB):
            def table(self, name):
                query_counts[name] = query_counts.get(name, 0) + 1
                return super().table(name)

        db = _CountingDB({
            "v_job_outreach_contacts": [
                _raw_job(
                    job_id=1, employee_count=200, headcount_source="apollo",
                    company_name="=cmd|' /C calc'!A0",
                    match_status="department_lead", email_status="unknown",
                    review_email="vp@acme.com", review_name="Jane VP", review_title="VP Engineering",
                    job_url="javascript:alert(1)",
                    published_at="2026-12-30",
                ),
                _raw_job(
                    job_id=2, employee_count=200, headcount_source="apollo",
                    company_name="=cmd|' /C calc'!A0",
                    match_status="department_lead", email_status="unknown",
                    review_email="vp@acme.com", review_name="Jane VP", review_title="VP Engineering",
                    job_url="https://acme.com/jobs/2",
                    published_at="2026-12-28",
                ),
                _raw_job(
                    job_id=3, employee_count=200, headcount_source="apollo",
                    match_status="department_lead", email_status="unknown",
                    review_email="bad@acme.com", review_name="Bad Lead", review_title="Head of Sales",
                ),
                _raw_job(
                    job_id=4, employee_count=200, headcount_source="apollo",
                    match_status="matched", email_status="verified",
                    best_email="restr@acme.com", best_contact_name="No Thanks", best_contact_title="Head of Product",
                    outreach_restricted=True,
                ),
            ],
            "company_contacts": [
                {
                    "domain": "acme.com",
                    "discovery": {"checks": {"vp@acme.com": "verified", "bad@acme.com": "invalid"}},
                    "primary_email": "vp@acme.com",
                    "primary_email_verified": "verified",
                    "alt_contacts": [],
                }
            ],
        })

        existing_priority = {
            "gone@acme.com": {
                "Priority Key": "gone@acme.com",
                "Open Jobs": "3",
                "Reason": "Active",
                "Human Notes": "Keep me!",
                "row_index": 2,
            },
            "already@acme.com": {
                "Priority Key": "already@acme.com",
                "Open Jobs": "0",
                "Reason": "Stale — no longer in live queue",
                "Human Notes": "Still kept",
                "row_index": 3,
            },
        }
        ops = {"added": {}, "updated": {}, "created": [], "headers": {}}

        class _MultiTabClient:
            def __init__(self):
                self.worksheet_name = "Job Outreach"
                self.token_refreshes = 0

            def list_worksheets(self):
                return ["Job Outreach", "Priority People"]

            def fetch_headers(self, end_column=None):
                cols = zs.PRIORITY_ZOHO_COLUMNS if self.worksheet_name == "Priority People" else zs.JOB_SHEET_COLUMNS
                return [label for label, _ in cols]

            def create_worksheet(self, name):
                ops["created"].append(name)

            def set_headers(self, hdrs):
                ops["headers"][self.worksheet_name] = hdrs

            def fetch_existing_records(self, key_column="Job Key"):
                return dict(existing_priority) if self.worksheet_name == "Priority People" else {}

            def add_records(self, rows):
                ops["added"].setdefault(self.worksheet_name, []).extend(rows)

            def update_records(self, rows):
                ops["updated"].setdefault(self.worksheet_name, []).extend(rows)

        client = _MultiTabClient()
        summary = zs.sync_jobs_to_zoho(db=db, client=client, env=env, include_priority=True)

        # Zero extra Supabase queries (1 each for view + company_contacts).
        self.assertEqual(query_counts, {"v_job_outreach_contacts": 1, "company_contacts": 1})
        self.assertEqual(client.worksheet_name, "Job Outreach")
        self.assertEqual(summary["priority_worksheet_name"], "Priority People")
        self.assertEqual(summary["priority_rows_added"], 1)
        self.assertEqual(summary["priority_rows_updated"], 1)
        self.assertEqual(summary["priority_rows_unchanged"], 0)
        self.assertEqual(summary["priority_rows_synced"], 2)
        self.assertNotIn("priority_error", summary)

        # Deduped to 1 actionable row (invalid & restricted excluded), overlaid verified, formula/URL safe.
        prio_added = ops["added"]["Priority People"]
        self.assertEqual(len(prio_added), 1)
        row = prio_added[0]
        self.assertEqual(row["Email"], "vp@acme.com")
        self.assertEqual(row["Open Jobs"], 2)
        self.assertEqual(row["Email Status"], "verified")
        self.assertTrue(row["Company"].startswith("'="))
        self.assertEqual(row["Sample Job URL"], "https://acme.com/jobs/2")

        # Stale row updated via partial payload preserving Human Notes; already-stale row skipped.
        prio_updated = ops["updated"]["Priority People"]
        self.assertEqual(len(prio_updated), 1)
        stale = prio_updated[0]
        self.assertEqual(stale["Priority Key"], "gone@acme.com")
        self.assertEqual(stale["Open Jobs"], 0)
        self.assertEqual(stale["row_index"], 2)
        self.assertNotIn("Human Notes", stale)

        # Score float tolerance: "420" vs 420.0 counts as unchanged on re-sync.
        self.assertFalse(
            zs._row_changed(
                {**row, "Score": 420.0},
                {**row, "Score": "420"},
                zs.PRIORITY_ZOHO_COLUMNS,
                zs._PRIORITY_ZOHO_INT_FIELDS,
                zs._PRIORITY_DATE_COLUMNS,
            )
        )

    def test_fetch_company_context_scopes_to_live_domains_and_profile_rows_check_scope(self):
        db = _FakeDB({
            "company_contacts": [
                {"domain": "acme.com", "discovery": {"checks": {"a@acme.com": "verified"}}},
                {"domain": "stale.com", "discovery": {"checks": {"s@stale.com": "verified"}}},
            ]
        })
        discoveries, _ = zs.fetch_company_context(db, domains={"ACME.COM"})
        self.assertEqual(set(discoveries), {"acme.com"})
        self.assertEqual(db.in_calls, [("domain", ["acme.com"])])
        self.assertEqual(zs.fetch_company_context(db, domains=set()), ({}, {}))

        # _profile_rows rejects wrong-country leaders and admits small-company founders at 30-100.
        rows = [
            _raw_job(
                domain="acme.com", location="Stockholm, Sweden",
                mapped_department="Electrical Engineering", employee_count=60,
                target_role="hiring_manager", match_status="missing_contact",
            ),
        ]
        disc = {
            "acme.com": {
                "profiles": [
                    {"name": "Hans Berg", "title": "Head of Electrical Engineering, Germany",
                     "linkedin_url": "https://www.linkedin.com/in/hans-berg", "provider": "site_crawl"},
                    {"name": "Maja Ek", "title": "Founder",
                     "linkedin_url": "https://www.linkedin.com/in/maja-ek", "provider": "site_crawl"},
                ]
            }
        }
        profs = list(zs._profile_rows(rows, disc))
        self.assertEqual([p["primary_name"] for p in profs], ["Maja Ek"])

    def test_priority_people_fail_soft_and_workflow_summary(self):
        env = {
            "ZOHO_CLIENT_ID": "id",
            "ZOHO_CLIENT_SECRET": "sec",
            "ZOHO_REFRESH_TOKEN": "tok",
            "ZOHO_WORKBOOK_ID": "wb",
        }
        db = _FakeDB({
            "v_job_outreach_contacts": [
                _raw_job(
                    job_id=1, employee_count=200, headcount_source="apollo",
                    match_status="matched", email_status="verified",
                    best_email="hm@acme.com", best_contact_name="Pat HM", best_contact_title="Head of Eng",
                )
            ],
            "company_contacts": [],
        })
        jobs_added = []

        class _FailPriorityClient:
            def __init__(self):
                self.worksheet_name = "Job Outreach"
                self.token_refreshes = 0

            def list_worksheets(self):
                return ["Job Outreach"]

            def fetch_headers(self, end_column=None):
                return [label for label, _ in zs.JOB_SHEET_COLUMNS]

            def fetch_existing_records(self, key_column="Job Key"):
                return {}

            def add_records(self, rows):
                jobs_added.extend(rows)

            def update_records(self, rows):
                pass

            def create_worksheet(self, name):
                raise RuntimeError("boom secret@acme.com")

        client = _FailPriorityClient()
        summary = zs.sync_jobs_to_zoho(db=db, client=client, env=env, include_priority=True)
        self.assertEqual(client.worksheet_name, "Job Outreach")
        self.assertEqual(summary["rows_synced"], 1)
        self.assertEqual(summary["errors"], [])
        self.assertEqual(summary["priority_error"], "RuntimeError")
        self.assertNotIn("secret@acme.com", json.dumps(summary))

        # Verify workflow passes --include-priority, sets ZOHO_PRIORITY_WORKSHEET_NAME, and renders summary.
        wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "contact-enrichment.yml"
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        steps = wf["jobs"]["enrich"]["steps"]
        zoho_step = next(s for s in steps if s.get("name") == "Sync job outreach to Zoho Sheet")
        self.assertIn("ZOHO_PRIORITY_WORKSHEET_NAME", zoho_step["env"])
        self.assertEqual(zoho_step["run"].count("--include-priority"), 2)

        summary_step = next(s for s in steps if s.get("name") == "Write job summary")
        py_src = summary_step["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        code = compile(py_src, "contact-enrichment-summary.py", "exec")
        with tempfile.TemporaryDirectory() as td:
            art = Path(td) / "artifacts"
            art.mkdir()
            (art / "summary.json").write_text(json.dumps({"dry_run": False}), encoding="utf-8")
            (art / "zoho_summary.json").write_text(json.dumps(summary), encoding="utf-8")
            out = Path(td) / "step_summary.md"
            old_cwd = os.getcwd()
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(out)}):
                try:
                    os.chdir(td)
                    exec(code, {})
                finally:
                    os.chdir(old_cwd)
            md = out.read_text(encoding="utf-8")
        self.assertIn("| Priority tab | Priority People |", md)
        self.assertIn("| Priority add / update / unchanged / synced | 0 / 0 / 0 / 0 |", md)
        self.assertIn("| Priority tab error | RuntimeError |", md)
        self.assertNotIn("@", md)


if __name__ == "__main__":
    unittest.main()
