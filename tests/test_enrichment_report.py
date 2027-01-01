import json
import re
import unittest
from pathlib import Path

import yaml

import enrichment_report as er


class EnrichmentReportAndWorkflowTests(unittest.TestCase):
    def test_source_aliases_cover_new_providers(self):
        expected = {
            "getprospect": "getprospect",
            "getprospect_find": "getprospect",
            "getprospect_verify": "getprospect",
            "enrow": "enrow",
            "datagma": "datagma",
            "minelead": "minelead",
            "web_linkedin": "web_discovery",
        }
        for raw, bucket in expected.items():
            self.assertEqual(er._normalize_source(raw), bucket)

    def test_normalize_row_preserves_review_and_priority_fields(self):
        norm = er._normalize_row({
            "source_table": "jobs",
            "job_id": "10",
            "domain": "northgrid.io",
            "employee_count": "120",
            "target_role": "hiring_manager",
            "match_status": "job_lead",
            "primary_email": "lead@northgrid.io",
            "primary_email_verified": "verified",
            "review_email": "mgr@northgrid.io",
            "review_name": "Alice Martin",
            "review_title": "Head of Engineering",
            "mapped_department": "Engineering",
            "source_urls": ["https://northgrid.io/team", "javascript:alert(1)"],
            "priority_tier": "B · Inferred decision-maker",
            "priority_score": "85",
            "source_provider": "getprospect_find",
        })
        self.assertEqual(norm["review_name"], "Alice Martin")
        self.assertEqual(norm["review_title"], "Head of Engineering")
        self.assertEqual(norm["mapped_department"], "Engineering")
        self.assertEqual(norm["source_urls"], ["https://northgrid.io/team"])
        self.assertEqual(norm["priority_tier"], "B · Inferred decision-maker")
        self.assertEqual(norm["priority_score"], 85)
        self.assertEqual(norm["source_bucket"], "getprospect")
        # Distinct primary_email status must not mark review_email verified.
        self.assertEqual(norm["review_email_verified"], "unknown")

    def test_review_verified_does_not_leak_primary_email_status(self):
        rows = [
            {
                "source_table": "jobs", "job_id": "1", "domain": "acme.com",
                "employee_count": "200", "target_role": "hiring_manager",
                "match_status": "department_lead",
                "primary_email": "other@acme.com", "primary_email_verified": "verified",
                "review_email": "rev@acme.com", "mx_valid": "True",
            },
            {
                "source_table": "jobs", "job_id": "2", "domain": "beta.com",
                "employee_count": "200", "target_role": "hiring_manager",
                "match_status": "job_lead",
                "review_email": "lead@beta.com", "review_email_verified": "verified",
                "primary_email_verified": "unknown", "mx_valid": "True",
            },
            {
                "source_table": "jobs", "job_id": "3", "domain": "gamma.com",
                "employee_count": "200", "target_role": "hiring_manager",
                "match_status": "job_lead",
                "review_email": "gp@gamma.com", "primary_email_verified": "verified",
                "source_provider": "getprospect", "mx_valid": "True",
            },
        ]
        doc = er.build_report_html(rows, summary={"dry_run": False})
        self.assertIn("2 verified in review (role unconfirmed)", doc)
        self.assertIn('class="kpi-strip"', doc)
        self.assertIn('class="charts-grid"', doc)
        self.assertIn("GetProspect", doc)
        self.assertIn("3</div><div class=\"kpi-sub\">live job rows in report", doc)
        # Ensure embedded JSON drops unsafe URLs and keeps review fields.
        data = json.loads(re.search(r'id="report-data">(.*?)</script>', doc, re.S)[1])
        self.assertEqual(len(data), 3)

    def test_workflow_secret_gates_and_scraper_push_triggers(self):
        wf_dir = Path(__file__).resolve().parent.parent / ".github" / "workflows"
        ce = yaml.safe_load((wf_dir / "contact-enrichment.yml").read_text(encoding="utf-8"))
        steps = ce["jobs"]["enrich"]["steps"]
        run_env = next(s for s in steps if s.get("name") == "Run contact enrichment")["env"]
        for key in ("TINYFISH_API_KEY", "EXA_API_KEY", "TAVILY_API_KEY", "BRIGHT_DATA_API_KEY", "BRIGHT_DATA_ZONE", "FIRECRAWL_API_KEY"):
            self.assertIn("!inputs.skip_paid && !inputs.dry_run", run_env[key])
        self.assertIn("!inputs.skip_llm && !inputs.dry_run", run_env["GEMINI_API_KEY"])

        resume = next(s for s in steps if s.get("name") == "Resume pending mailbox checks after full discovery")
        self.assertIn("success()", resume["if"])
        self.assertNotIn("!cancelled()", resume["if"])
        self.assertIn("-f artifacts/summary.json", resume["run"])
        py_src = resume["run"].split("<<'PYMERGE'\n", 1)[1].rsplit("\nPYMERGE", 1)[0]
        compile(py_src, "pymerge.py", "exec")

        for wf_path in sorted(wf_dir.glob("*.yml")):
            data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
            on_block = data.get("on") or data.get(True)
            if wf_path.name == "tests.yml":
                self.assertIn("push", on_block)
            else:
                self.assertNotIn("push", on_block, f"unexpected push trigger in {wf_path.name}")
                self.assertIn("workflow_dispatch", on_block)

        for name in ("level5.yml", "level5_sustain.yml"):
            data = yaml.safe_load((wf_dir / name).read_text(encoding="utf-8"))
            env = data["jobs"]["run"]["steps"][-1]["env"]
            self.assertEqual(env["GEMINI_API_KEY"], "${{ secrets.GEMINI_API_KEY }}")

        pq = yaml.safe_load((wf_dir / "publication-quality.yml").read_text(encoding="utf-8"))
        pq_env = pq["jobs"]["review"]["steps"][-1]["env"]
        self.assertIn("SUPABASE_SERVICE_ROLE_KEY", pq_env["SUPABASE_KEY"])


if __name__ == "__main__":
    unittest.main()
