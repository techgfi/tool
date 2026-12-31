import unittest
from datetime import date
from unittest.mock import Mock, patch

import zoho_sync as zs
import llm_extract as llm
from enrichment_usage import Usage


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(domain="northgrid.io", company_name="Northgrid", source_table="jobs", job_id=42,
                        title="Electrical Engineer", job_url="https://northgrid.io/jobs/42",
                        target_role="hiring_manager", best_email="alice@northgrid.io",
                        best_contact_name="Alice Martin", best_contact_title="Hiring Manager",
                        match_status="matched", email_status="verified", match_evidence="Named in listing",
                        employee_count=100, headcount_source="apollo")

    def test_same_row_evidence_and_restriction_veto(self):
        self.assertTrue(zs._confirmed_jobs([self.row]))
        for changes in ({"job_url": "javascript:alert(1)"}, {"best_contact_name": ""},
                        {"best_email": "jobs@northgrid.io"}, {"match_status": "job_lead"},
                        {"best_contact_title": "Recruiter"}, {"email_status": "mx_valid"}):
            self.assertFalse(zs._confirmed_jobs([{**self.row, **changes}]))
        for changes in ({"outreach_restricted": True}, {"email_status": "invalid"},
                        {"best_contact_name": "Peter Smith"}):
            self.assertFalse(zs._confirmed_jobs([self.row, {**self.row, **changes}]))

    def test_getprospect_overlay_and_tracker_controls(self):
        checks = {}
        zs._record_email_verdict(checks, "Alice@northgrid.io", "valid")
        self.assertEqual(checks["alice@northgrid.io"], "verified")
        zs._record_email_verdict(checks, "Alice@northgrid.io", "invalid")
        zs._record_email_verdict(checks, "Alice@northgrid.io", "valid")
        self.assertEqual(checks["alice@northgrid.io"], "invalid")
        blocked, held = zs._holds({"a": {"Status": "Do not contact", "Email": "A@test.com"},
                                   "b": {"Domain": "northgrid.io", "Last Contacted": "2026-12-27"}},
                                  date(2026, 12, 31))
        self.assertIn("a@test.com", blocked)
        self.assertIn("northgrid.io", held)

    def test_verified_view_reads_back_and_preserves_manual_fields(self):
        client = Mock(worksheet_name="Job Outreach")
        priority = zs._prepare_priority_rows([self.row])
        self.assertEqual(len(priority), 1)
        email = self.row["best_email"]
        stored = {priority[0][0]: {"row_index": 2, "Owner": "Sam", "Status": "New"}}
        with patch.object(zs, "_sheet_index", return_value={}):
            client.fetch_existing_records.return_value = {email: {"Contact Name": "Alice Martin",
                "Company": "Northgrid", "Job URL": self.row["job_url"]}}
            _, stats = zs._sync_workspace(client, [], [self.row], priority, stored, 50, date.today())
            self.assertEqual(stats["eligible_verified"], 1)
            self.assertNotIn("Owner", client.update_records.call_args.args[0][0])
            client.fetch_existing_records.return_value = {}
            with self.assertRaises(zs.ZohoAPIError):
                zs._sync_workspace(client, [], [self.row], priority, stored, 50, date.today())
        self.assertEqual(client.worksheet_name, "Job Outreach")

    def test_compare_and_set_refuses_concurrent_spend(self):
        db = Mock()
        table = db.table.return_value
        table.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = [{"credits_used": 10}]
        table.update.return_value.eq.return_value.eq.return_value.eq.return_value.execute.return_value.data = []
        usage = Usage(db)
        self.assertFalse(usage.reserve("tavily"))
        self.assertFalse(usage.reserve("tavily"))
        table.update.assert_called_once()

    @patch("llm_extract.requests.post")
    @patch("groq.Groq")
    @patch("llm_extract.time.sleep")
    def test_fallback_uses_separate_credentials(self, sleep, groq, post):
        exc = Exception()
        exc.status_code = 429
        groq.return_value.chat.completions.create.side_effect = exc
        post.return_value.status_code = 200
        post.return_value.text = '{"choices":[{"finish_reason":"stop","message":{"content":"{}"}}]}'
        ext = llm.build_extractor(env={"API_KEY1":"one","GEMINI_API_KEY":"two"}, models=("groq-test",))
        self.assertEqual(ext.extract("Contact our team.")["status"], "ok")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer two")
        self.assertEqual(groq.call_args.kwargs["api_key"], "one")

    def test_rank_person_whitespace_write_view_churn_hold_safety_and_best_email_overlay(self):
        # _rank_person collapses internal whitespace in name matching.
        fit_row = {**self.row, "review_name": "Alice  Martin", "match_status": "job_lead",
                   "review_title": "Head of Electrical Engineering"}
        prio = {"Email Status": "verified", "Restricted": "No", "Domain": "northgrid.io",
                "Contact Name": "Alice Martin", "Tier": "", "Score": 0, "Reason": ""}
        zs._rank_person(prio, None, (85, "Inferred", fit_row))
        self.assertEqual(prio["Score"], 85)
        self.assertTrue(prio["Tier"].startswith("B"))

        # _write_view normalizes int and date fields to avoid phantom rewrite churn.
        fc = Mock(worksheet_name=zs.GAPS)
        existing_gaps = {"northgrid.io|eng": {
            "row_index": 2, "Gap Key": "northgrid.io|eng",
            "Open Jobs": "10.0", "Unrestricted Jobs": "10.0", "Score": "120.0",
        }}
        rows_gaps = {"northgrid.io|eng": {
            "Gap Key": "northgrid.io|eng", "Open Jobs": 10, "Unrestricted Jobs": 10, "Score": 120,
        }}
        self.assertEqual(zs._write_view(fc, [zs.GAPS], zs.GAPS, zs.GAP_FIELDS, existing_gaps, rows_gaps, 50, archive=False), 0)
        fc.update_records.assert_not_called()

        fc_ver = Mock(worksheet_name=zs.VERIFIED)
        fc_ver.fetch_existing_records.return_value = {"alice@northgrid.io": {
            "Contact Name": "Alice Martin", "Company": "Northgrid", "Job URL": self.row["job_url"],
        }}
        existing_ver = {"alice@northgrid.io": {
            "row_index": 2, "Email": "alice@northgrid.io", "Open Jobs": "2.0",
            "First Verified": "2026-12-31T00:00:00Z", "Contact Name": "Alice Martin",
            "Company": "Northgrid", "Job URL": self.row["job_url"],
        }}
        rows_ver = {"alice@northgrid.io": {
            "Email": "alice@northgrid.io", "Open Jobs": 2, "First Verified": "2026-12-31",
            "Contact Name": "Alice Martin", "Company": "Northgrid", "Job URL": self.row["job_url"],
        }}
        self.assertEqual(zs._write_view(fc_ver, [zs.VERIFIED], zs.VERIFIED, zs.VERIFIED_FIELDS, existing_ver, rows_ver, 50, archive=False), 0)
        fc_ver.update_records.assert_not_called()

        # SAFETY: unreadable Last Contacted holds the company until corrected (CONTACT_ENRICHMENT.md).
        _, held = zs._holds({"c": {"Domain": "northgrid.io", "Last Contacted": "TBD"}}, date(2026, 12, 31))
        self.assertIn("northgrid.io", held)

        # _overlay_review_email_status also promotes best_email when discovery.checks says verified.
        self.assertEqual(
            zs._overlay_review_email_status(
                {"domain": "northgrid.io", "email_status": "mx_valid"},
                "alice@northgrid.io", "", {"northgrid.io": {"alice@northgrid.io": "verified"}},
            ),
            "verified",
        )
        self.assertEqual(
            zs._overlay_review_email_status(
                {"domain": "northgrid.io", "email_status": "mx_valid"},
                "alice@other.io", "", {"northgrid.io": {"alice@other.io": "verified"}},
            ),
            "mx_valid",
        )

    def test_workspace_calls_list_worksheets_once_and_runs_review_evidence_before_job_rows(self):
        rev_row = dict(
            domain="northgrid.io", company_name="Northgrid", source_table="jobs", job_id=42,
            title="Electrical Engineer", job_url="https://northgrid.io/jobs/42",
            target_role="hiring_manager", review_email="alice@northgrid.io",
            review_name="Alice Martin", review_title="Head of (job listing)",
            match_status="job_lead", email_status="unknown", location="Stockholm, Sweden",
            match_evidence="Alice Martin, Head of Electrical Engineering",
            employee_count=510, headcount_source="apollo",
        )
        env = {
            "ZOHO_CLIENT_ID": "id", "ZOHO_CLIENT_SECRET": "sec",
            "ZOHO_REFRESH_TOKEN": "tok", "ZOHO_WORKBOOK_ID": "wb",
            "ZOHO_OUTREACH_VIEWS": "true",
        }
        client = Mock(token_refreshes=0, worksheet_name="Job Outreach")
        client.list_worksheets.return_value = [
            "Contacts", "Job Outreach", "Priority People", zs.TRACKER, zs.VERIFIED, zs.GAPS,
        ]
        client.fetch_headers.side_effect = lambda end_column=None: (
            [label for label, _ in zs.JOB_SHEET_COLUMNS] if client.worksheet_name == "Job Outreach"
            else [label for label, _ in zs.PRIORITY_ZOHO_COLUMNS] if client.worksheet_name == "Priority People"
            else list(zs.TRACK_FIELDS) if client.worksheet_name == zs.TRACKER
            else list(zs.VERIFIED_FIELDS) if client.worksheet_name == zs.VERIFIED
            else list(zs.GAP_FIELDS)
        )
        added_jobs = []
        client.fetch_existing_records.return_value = {}
        client.add_records.side_effect = lambda rows: (
            added_jobs.extend(rows) if client.worksheet_name == "Job Outreach" else None
        )
        with patch.object(zs, "fetch_live_job_outreach", return_value=[rev_row]), \
             patch.object(zs, "fetch_company_context", return_value=(
                 {"northgrid.io": {"checks": {"alice@northgrid.io": "verified"}}},
                 {"northgrid.io": {"alice@northgrid.io": "verified"}},
             )), \
             patch("contact_enrichment.load_raw_descriptions", return_value={
                 ("jobs", 42): "You report to the Head of Electrical Engineering."
             }):
            summary = zs.sync_jobs_to_zoho(db=Mock(), client=client, env=env, include_priority=True)
        self.assertEqual(client.list_worksheets.call_count, 1)
        self.assertEqual(added_jobs[0]["Review Title"], "Head of Electrical Engineering")
        self.assertEqual(summary["outreach"]["tiers"], {"B · Inferred decision-maker": 1})
