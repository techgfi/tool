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
        self.assertEqual(table.update.call_count, 2)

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

    def test_verified_leads_preserved_holds_expanded_mx_surfaced_and_rank_not_diffed(self):
        # Verified Leads rows leaving the live set keep Email/Name/Company and only zero Open Jobs.
        fc_ver = Mock(worksheet_name=zs.VERIFIED)
        fc_ver.fetch_existing_records.return_value = {}
        old_ver = {"old@northgrid.io": {
            "row_index": 2, "Email": "old@northgrid.io", "Contact Name": "Old Lead",
            "Company": "Northgrid", "Open Jobs": "2",
        }}
        zs._write_view(fc_ver, [zs.VERIFIED], zs.VERIFIED, zs.VERIFIED_FIELDS, old_ver, {}, 50, archive=True)
        fc_ver.update_records.assert_called_once_with([{"row_index": 2, "Open Jobs": 0}])

        # Expanded _holds statuses block re-contact; LinkedIn-only Priority Keys stay present; "No response" stays eligible for follow-up.
        for status in ("Replied", "Meeting booked", "Not interested", "Wrong person", "Left company", "Bad email"):
            b, _ = zs._holds({"k": {"Status": status, "Email": "x@co.io", "Priority Key": "email:x@co.io|co.io"}}, date(2026, 12, 31))
            self.assertIn("x@co.io", b, status)
        b_nr, _ = zs._holds({"k": {"Status": "No response", "Email": "nr@co.io", "Priority Key": "email:nr@co.io|co.io"}}, date(2026, 12, 31))
        self.assertNotIn("nr@co.io", b_nr)

        # mx_valid matched lead surfaces as B · Verify mailbox (Score 50), not Research (0).
        mx_row = {"Email Status": "mx_valid", "Match Status": "matched", "Restricted": "No",
                  "Domain": "northgrid.io", "Contact Name": "Alice Martin", "Tier": "", "Score": 0, "Reason": ""}
        zs._rank_person(mx_row, None, None)
        self.assertEqual(mx_row["Tier"], "B · Verify mailbox")
        self.assertEqual(mx_row["Score"], 50)

        # Diacritic mismatch passes _rank_person cleanly via _canonical_name.
        fit_row = {**self.row, "review_name": "Åsa Lind", "match_status": "job_lead",
                   "review_title": "Head of Electrical Engineering"}
        prio = {"Email Status": "verified", "Restricted": "No", "Domain": "northgrid.io",
                "Contact Name": "Asa Lind", "Tier": "", "Score": 0, "Reason": ""}
        zs._rank_person(prio, None, (85, "Inferred", fit_row))
        self.assertEqual(prio["Score"], 85)

        # Rank-only shift in Priority People does NOT trigger a rewrite churn update.
        pc = Mock(worksheet_name="Priority People")
        pc.fetch_headers.return_value = [label for label, _ in zs.PRIORITY_ZOHO_COLUMNS]
        rec = {label: "" for label, _ in zs.PRIORITY_ZOHO_COLUMNS}
        rec.update({"Priority Key": "email:a@b.io|b.io", "Rank": "1", "Score": 900.0, "Open Jobs": "1", "row_index": 2})
        pc.fetch_existing_records.return_value = {"email:a@b.io|b.io": rec}
        mapped = {k: v for k, v in rec.items() if k != "row_index"}
        mapped["Rank"] = 5
        stats = zs._sync_priority_tab(pc, ["Priority People"], "Priority People", [("email:a@b.io|b.io", mapped)], 50)
        self.assertEqual(stats["priority_rows_updated"], 0)
        self.assertEqual(stats["priority_rows_unchanged"], 1)
        pc.update_records.assert_not_called()

    def test_apollo_single_word_founder_drop_reasons_held_queue_gaps_key_and_workspace_guard(self):
        from collections import Counter
        apollo_founder = {
            **self.row, "target_role": "founder", "best_email_source": "apollo",
            "best_contact_name": "Shubham", "best_contact_title": "Co-Founder",
        }
        drops = Counter()
        self.assertIn("alice@northgrid.io", zs._confirmed_jobs([apollo_founder], drop_reasons=drops))
        self.assertEqual(drops, {})
        # Strictly rejected for non-Apollo, unverified, HM, or generic non-name word.
        for bad in (
            {**apollo_founder, "best_email_source": "site_crawl"},
            {**apollo_founder, "email_status": "mx_valid"},
            {**apollo_founder, "target_role": "hiring_manager"},
            {**apollo_founder, "best_contact_name": "Admin"},
        ):
            d = Counter()
            self.assertFalse(zs._confirmed_jobs([bad], drop_reasons=d))
            self.assertTrue(d)

        # Held domain in Job Outreach does NOT show Queue=Verified.
        prepared = zs._prepare_job_rows([self.row], "2027-01-01T00:00:00+00:00", held_domains={"northgrid.io"})
        self.assertEqual(prepared[0]["queue"], "Held (7d cooldown)")
        self.assertIn("Company cooldown hold from tracker", prepared[0]["evidence"])

        # Empty-domain department gaps do not collide on "|<dept>".
        gaps_raw = [
            {**self.row, "domain": "", "company_name": "Alpha Co", "match_status": "missing_contact",
             "best_email": "", "department": "Engineering"},
            {**self.row, "job_id": 99, "domain": "", "company_name": "Beta Co", "match_status": "missing_contact",
             "best_email": "", "department": "Engineering"},
        ]
        written = {}
        with patch.object(zs, "_write_view", side_effect=lambda _c, _s, tab, _f, _e, rows, *_a, **_kw: written.setdefault(tab, rows)), \
             patch.object(zs, "_sheet_index", return_value={}):
            _, stats = zs._sync_workspace(None, [], gaps_raw, [], {}, 50, date.today())
        self.assertEqual(len(written[zs.GAPS]), 2)
        self.assertIn("confirmed_drop_reasons", stats)

        # If _sync_workspace throws, _sync_priority_tab is NOT called with raw P1/P4/P6/P7 tiers.
        client = Mock(worksheet_name="Job Outreach")
        client.list_worksheets.return_value = ["Job Outreach", zs.TRACKER]
        client.fetch_existing_records.return_value = {}
        client.fetch_headers.return_value = [label for label, _ in zs.JOB_SHEET_COLUMNS]
        env = {"ZOHO_OUTREACH_VIEWS": "true"}
        with patch.object(zs, "fetch_live_job_outreach", return_value=[self.row]), \
             patch.object(zs, "fetch_company_context", return_value=({"northgrid.io": {}}, {})), \
             patch.object(zs, "_review_evidence"), \
             patch.object(zs, "_sheet_index", return_value={}), \
             patch.object(zs, "_sync_workspace", side_effect=zs.ZohoAPIError("Verified Leads readback failed")), \
             patch.object(zs, "_sync_priority_tab") as prio_sync:
            summary = zs.sync_jobs_to_zoho(db=Mock(), client=client, env=env, include_priority=True)
        prio_sync.assert_not_called()
        self.assertIn("outreach_view_sync_failed", summary["errors"])
