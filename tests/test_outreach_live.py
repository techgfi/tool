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
