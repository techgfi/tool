import unittest

import outreach_exports as oe


class OutreachExportsTests(unittest.TestCase):
    def test_recipient_rows_prefers_verified_over_newer_check_mailbox(self):
        rows = [
            {
                "primary_email": "alice@acme.io", "match_status": "matched", "queue": "verified",
                "primary_email_verified": "verified", "published_at": "2026-12-01",
                "source_table": "jobs", "job_id": 1, "recipient_restricted": False,
            },
            {
                "primary_email": "alice@acme.io", "match_status": "matched", "queue": "check_mailbox",
                "primary_email_verified": "mx_valid", "published_at": "2026-12-30",
                "source_table": "jobs", "job_id": 2, "recipient_restricted": False,
            },
        ]
        out = list(oe.recipient_rows(rows))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["queue"], "verified")
        self.assertEqual(out[0]["job_id"], 1)
        self.assertEqual(out[0]["job_count"], 2)

    def test_job_export_preserves_non_pii_diagnostic_notes(self):
        company = {
            "notes": "mx:Google Workspace wikidata:Q12345 site_spa Fuzzy headcount (20-45). linkedin_only hunter_checks:2",
        }
        jd = {"source_table": "jobs", "job_id": 1, "domain": "acme.io", "updated_at": "2027-01-01", "outreach": {}}
        row = oe.job_export({}, jd, company)
        for token in ("mx:Google Workspace", "wikidata:Q12345", "site_spa", "Fuzzy headcount (20-45).", "linkedin_only"):
            self.assertIn(token, row["notes"])
        self.assertNotIn("hunter_checks", row["notes"])

    def test_annotate_queue_does_not_propagate_company_hold_as_opt_out(self):
        rows = [
            {
                "domain": "acme.io", "employee_count": 100, "target_role": "hiring_manager",
                "primary_email": "alice@acme.io", "primary_email_verified": "verified",
                "match_status": "matched", "outreach_restricted": True, "company_hold": True,
            },
            {
                "domain": "acme.io", "employee_count": 100, "target_role": "hiring_manager",
                "primary_email": "alice@acme.io", "primary_email_verified": "verified",
                "match_status": "matched", "outreach_restricted": False,
            },
            {
                "domain": "beta.io", "employee_count": 100, "target_role": "hiring_manager",
                "primary_email": "bob@beta.io", "primary_email_verified": "verified",
                "match_status": "matched", "outreach_restricted": True,
            },
            {
                "domain": "beta.io", "employee_count": 100, "target_role": "hiring_manager",
                "primary_email": "bob@beta.io", "primary_email_verified": "verified",
                "match_status": "matched", "outreach_restricted": False,
            },
        ]
        oe.annotate_queue(rows)
        self.assertEqual(rows[0]["queue"], "restricted")
        self.assertFalse(rows[1]["recipient_restricted"])
        self.assertEqual(rows[1]["queue"], "verified")
        self.assertTrue(rows[3]["recipient_restricted"])
        self.assertEqual(rows[3]["queue"], "restricted")


if __name__ == "__main__":
    unittest.main()
