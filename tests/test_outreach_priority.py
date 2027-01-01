import csv
import json
import tempfile
import unittest
from pathlib import Path

import outreach_priority as op


def _job_row(**overrides):
    base = {
        "source_table": "jobs",
        "job_id": 1,
        "published_at": "2026-12-20",
        "company_name": "Example Corp",
        "domain": "example.com",
        "title": "Senior Engineer",
        "department": "Engineering",
        "mapped_department": "Engineering",
        "location": "Stockholm",
        "job_url": "https://example.com/jobs/1",
        "employee_count": 200,
        "headcount_source": "wikidata",
        "size_bucket": "mid_30_300",
        "target_role": "hiring_manager",
        "best_email": None,
        "best_email_source": "none",
        "best_contact_name": None,
        "best_contact_title": None,
        "best_linkedin_url": None,
        "company_linkedin_url": "https://www.linkedin.com/company/example-corp",
        "email_status": "unknown",
        "confidence": "none",
        "match_status": "missing_contact",
        "match_evidence": "",
        "review_email": None,
        "review_name": None,
        "review_title": None,
        "outreach_restricted": False,
        "contact_index": 1,
    }
    base.update(overrides)
    return base


class OutreachPriorityTests(unittest.TestCase):
    def test_deduplicates_hundreds_of_afry_style_rows(self):
        rows = []
        # 250 AFRY rows collapse to just 2 distinct hiring managers + 1 gap dept.
        for i in range(1, 201):
            rows.append(_job_row(
                job_id=i,
                company_name="AFRY",
                domain="afry.com",
                title=f"Electrical Engineer #{i}",
                mapped_department="Electrical Engineering" if i <= 150 else "Operations",
                employee_count=19000,
                size_bucket="enterprise_gt300",
                target_role="hiring_manager",
                best_email="anna.berg@afry.com",
                best_contact_name="Anna Berg",
                best_contact_title="Hiring Manager",
                best_email_source="jd_direct",
                email_status="verified" if i == 10 else "mx_valid",
                confidence="high" if i == 10 else "medium",
                match_status="matched",
                job_url=f"https://afry.com/jobs/{i}",
                published_at=f"2026-12-{(i % 28) + 1:02d}",
                match_evidence="Hiring Manager · https://afry.com/team/electrical",
            ))
        # Add duplicate contact_index row for job_id=1 to confirm open_jobs_count counts unique jobs.
        rows.append(_job_row(
            job_id=1,
            contact_index=2,
            company_name="AFRY",
            domain="afry.com",
            title="Electrical Engineer #1",
            mapped_department="Electrical Engineering",
            employee_count=19000,
            best_email="anna.berg@afry.com",
            best_contact_name="Anna Berg",
            best_contact_title="Hiring Manager",
            email_status="mx_valid",
            match_status="matched",
        ))
        for i in range(201, 251):
            rows.append(_job_row(
                job_id=i,
                company_name="AFRY",
                domain="afry.com",
                title=f"Civil Engineer #{i}",
                mapped_department="Civil Engineering",
                employee_count=19000,
                best_email="erik.lind@afry.com",
                best_contact_name="Erik Lind",
                best_contact_title="Hiring Manager",
                email_status="mx_valid",
                confidence="medium",
                match_status="matched",
                job_url=f"https://afry.com/jobs/{i}",
            ))

        queue = op.build_priority_queue(rows, max_samples=4)
        self.assertEqual(len(queue), 2)

        anna, erik = queue[0], queue[1]
        self.assertEqual(anna["email"], "anna.berg@afry.com")
        self.assertEqual(anna["open_jobs_count"], 200)
        self.assertEqual(anna["best_email_status"], "verified")
        self.assertEqual(anna["departments"], ["Electrical Engineering", "Operations"])
        self.assertEqual(len(anna["sample_job_titles"]), 4)
        self.assertEqual(len(anna["sample_job_urls"]), 4)
        self.assertEqual(anna["source_urls"], ["https://afry.com/team/electrical"])
        self.assertEqual(anna["size_bucket"], "30+")
        self.assertEqual(anna["raw_size_bucket"], "enterprise_gt300")
        self.assertEqual(anna["priority_tier"], "P4_hiring_manager_verified")

        self.assertEqual(erik["email"], "erik.lind@afry.com")
        self.assertEqual(erik["open_jobs_count"], 50)
        self.assertEqual(erik["priority_tier"], "P5_hiring_manager_mx")
        self.assertGreater(anna["priority_score"], erik["priority_score"])

    def test_sticky_restriction_and_text_warning_propagation(self):
        rows = [
            _job_row(
                job_id=1,
                domain="nordic.se",
                company_name="Nordic Wind",
                employee_count=12,
                target_role="founder",
                best_email="maya@nordic.se",
                best_contact_name="Maya Holm",
                best_contact_title="Co-Founder",
                email_status="verified",
                match_status="matched",
                outreach_restricted=False,
            ),
            # Another listing sharing the email flags Swedish "undanber".
            _job_row(
                job_id=2,
                domain="nordic.se",
                company_name="Nordic Wind",
                employee_count=12,
                target_role="founder",
                review_email="maya@nordic.se",
                review_name="Maya Holm",
                review_title="Co-Founder",
                match_status="verify_email",
                hiring_clue="Vi undanber oss kontakt från rekryteringsbolag.",
            ),
            # Separate restricted boolean on another domain's listing.
            _job_row(
                job_id=3,
                domain="acme.io",
                company_name="Acme",
                employee_count=8,
                target_role="founder",
                best_email="leo@acme.io",
                best_contact_name="Leo Park",
                best_contact_title="Founder & CEO",
                email_status="verified",
                match_status="matched",
                outreach_restricted=False,
            ),
            _job_row(
                job_id=4,
                domain="acme.io",
                company_name="Acme",
                employee_count=8,
                target_role="founder",
                best_email="leo@acme.io",
                outreach_restricted=True,
            ),
        ]

        actionable = op.build_priority_queue(rows)
        self.assertEqual(actionable, [])

        audited = op.rollup_people(rows)
        by_email = {r["email"]: r for r in audited}
        self.assertTrue(by_email["maya@nordic.se"]["restricted"])
        self.assertEqual(by_email["maya@nordic.se"]["priority_tier"], "EXCLUDED_restricted")
        self.assertFalse(by_email["maya@nordic.se"]["actionable"])
        self.assertTrue(by_email["leo@acme.io"]["restricted"])

        gaps = op.build_company_dept_gaps(rows)
        self.assertEqual(len(gaps), 2)
        for gap in gaps:
            self.assertEqual(gap["actionable_contacts_count"], 0)
            self.assertEqual(gap["restricted_jobs_count"], 1)
            self.assertEqual(gap["unrestricted_jobs_count"], 1)
            self.assertEqual(gap["gap_type"], "no_contact_known_headcount")

        # When every listing in a (domain, dept) is restricted, gap_type is all_restricted (score 0).
        all_rest = [
            _job_row(
                job_id=10,
                domain="closed.se",
                company_name="Closed AB",
                employee_count=10,
                target_role="founder",
                best_email="eva@closed.se",
                best_contact_name="Eva Lind",
                best_contact_title="Founder",
                email_status="verified",
                match_status="matched",
                outreach_restricted=True,
            ),
        ]
        all_rest_gaps = op.build_company_dept_gaps(all_rest)
        self.assertEqual(len(all_rest_gaps), 1)
        self.assertEqual(all_rest_gaps[0]["gap_type"], "all_restricted")
        self.assertEqual(all_rest_gaps[0]["gap_score"], 0)

    def test_ranking_hierarchy_startup_over_megacorp_and_exclusions(self):
        rows = [
            # Recruiter (must be excluded even with verified email and 500 jobs).
            _job_row(
                job_id=1,
                domain="rec.com",
                company_name="Rec Corp",
                employee_count=5000,
                best_email="sara.recruiter@rec.com",
                best_contact_name="Sara Lee",
                best_contact_title="Talent Acquisition Manager",
                email_status="verified",
                match_status="matched",
            ),
            # Same email re-labeled as Hiring Manager on another listing must still stay excluded!
            _job_row(
                job_id=2,
                domain="rec.com",
                company_name="Rec Corp",
                employee_count=5000,
                best_email="sara.recruiter@rec.com",
                best_contact_name="Sara Lee",
                best_contact_title="Hiring Manager",
                email_status="verified",
                match_status="matched",
            ),
            # Generic inbox (excluded).
            _job_row(
                job_id=3,
                domain="gen.com",
                company_name="Gen Co",
                employee_count=10,
                target_role="founder",
                best_email="careers@gen.com",
                best_contact_name="Gen Team",
                best_contact_title="Founder",
                email_status="verified",
                match_status="matched",
            ),
            # Invalid mailbox (excluded).
            _job_row(
                job_id=4,
                domain="bad.com",
                company_name="Bad Co",
                employee_count=10,
                target_role="founder",
                best_email="bob@bad.com",
                best_contact_name="Bob Ross",
                best_contact_title="Founder",
                email_status="invalid",
                match_status="matched",
            ),
            # Dept lead review (30+)
            _job_row(
                job_id=5,
                domain="dept.com",
                company_name="Dept Inc",
                employee_count=800,
                review_email="nina@dept.com",
                review_name="Nina Patel",
                review_title="Head of Engineering",
                email_status="mx_valid",
                match_status="department_lead",
            ),
            # LinkedIn-only founder (<30)
            _job_row(
                job_id=6,
                domain="li.io",
                company_name="LI Startup",
                employee_count=9,
                target_role="founder",
                best_contact_name="Omar Ali",
                best_contact_title="Co-Founder",
                best_linkedin_url="https://linkedin.com/in/omar-ali",
                match_status="missing_contact",
            ),
            # Startup verified founder (<30)
            _job_row(
                job_id=7,
                domain="tiny.ai",
                company_name="Tiny AI",
                employee_count=7,
                target_role="founder",
                best_email="ada@tiny.ai",
                best_contact_name="Ada Lovelace",
                best_contact_title="Founder & CEO",
                email_status="verified",
                confidence="high",
                match_status="matched",
            ),
            # Startup review founder (<30)
            _job_row(
                job_id=8,
                domain="seed.ai",
                company_name="Seed AI",
                employee_count=14,
                target_role="founder",
                review_email="linus@seed.ai",
                review_name="Linus Torvalds",
                review_title="Co-Founder",
                email_status="unverified",
                confidence="low",
                match_status="verify_email",
            ),
        ]
        # Mega-corp confirmed hiring manager across 400 open jobs must still rank below <30 review founder.
        for i in range(100, 500):
            rows.append(_job_row(
                job_id=i,
                domain="mega.com",
                company_name="Mega Corp",
                employee_count=25000,
                best_email="chief@mega.com",
                best_contact_name="Grace Hopper",
                best_contact_title="Hiring Manager",
                email_status="verified",
                confidence="high",
                match_status="matched",
                job_url=f"https://mega.com/jobs/{i}",
            ))
        # Unknown headcount range crossing 30 must NOT enter actionable tiers.
        rows.append(_job_row(
            job_id=999,
            domain="fuzzy.io",
            company_name="Fuzzy IO",
            employee_count=None,
            employee_min=11,
            employee_max=50,
            headcount_source="reported_range",
            size_bucket="startup_lt30",
            target_role="founder",
            best_email="pat@fuzzy.io",
            best_contact_name="Pat Kim",
            best_contact_title="Founder",
            email_status="verified",
            match_status="matched",
        ))

        queue = op.build_priority_queue(rows)
        emails_or_names = [r["email"] or r["contact_name"] for r in queue]
        self.assertEqual(
            emails_or_names,
            [
                "ada@tiny.ai",
                "chief@mega.com",
                "linus@seed.ai",
                "nina@dept.com",
                "Omar Ali",
            ],
        )
        tiers = [r["priority_tier"] for r in queue]
        self.assertEqual(
            tiers,
            [
                "P1_startup_verified_founder",
                "P4_hiring_manager_verified",
                "P3_startup_review_founder",
                "P7_dept_lead_review",
                "P8_linkedin_lead",
            ],
        )

        # Ensure conflicting range landed in P9_needs_research (non-actionable), never P1.
        audited = {r["email"]: r for r in op.rollup_people(rows) if r["email"]}
        self.assertEqual(audited["pat@fuzzy.io"]["size_bucket"], "unknown")
        self.assertEqual(audited["pat@fuzzy.io"]["priority_tier"], "P9_needs_research")
        self.assertFalse(audited["pat@fuzzy.io"]["actionable"])
        self.assertEqual(audited["sara.recruiter@rec.com"]["priority_tier"], "EXCLUDED_recruiter")
        self.assertEqual(audited["careers@gen.com"]["priority_tier"], "EXCLUDED_generic")
        self.assertEqual(audited["bob@bad.com"]["priority_tier"], "EXCLUDED_invalid")

    def test_company_department_gap_ranking(self):
        rows = []
        # Assystem: 612 jobs, 0 contacts.
        for i in range(1, 613):
            rows.append(_job_row(
                job_id=i,
                domain="assystem.com",
                company_name="Assystem",
                title=f"Nuclear Engineer {i}",
                mapped_department="Engineering",
                employee_count=None,
                employee_min=7000,
                employee_max=8000,
                headcount_source="reported_range",
                size_bucket="enterprise_gt300",
                target_role="hiring_manager",
                match_status="missing_contact",
                job_url=f"https://assystem.com/jobs/{i}",
            ))
        # AFRY Electrical: 10 jobs, 1 verified contact -> NOT a gap.
        for i in range(700, 710):
            rows.append(_job_row(
                job_id=i,
                domain="afry.com",
                company_name="AFRY",
                mapped_department="Electrical Engineering",
                employee_count=19000,
                best_email="lead@afry.com",
                best_contact_name="Lead One",
                best_contact_title="Hiring Manager",
                email_status="verified",
                match_status="matched",
            ))
        # AFRY Civil: 25 jobs, 0 contacts -> IS a gap.
        for i in range(710, 735):
            rows.append(_job_row(
                job_id=i,
                domain="afry.com",
                company_name="AFRY",
                mapped_department="Civil Engineering",
                employee_count=19000,
                match_status="missing_contact",
            ))
        # Missing domain company: 5 jobs.
        for i in range(800, 805):
            rows.append(_job_row(
                job_id=i,
                domain="",
                company_name="Stealth Grid",
                mapped_department="Operations",
                employee_count=None,
                match_status="missing_domain",
            ))
        # Startup <30 gap: 3 jobs.
        for i in range(810, 813):
            rows.append(_job_row(
                job_id=i,
                domain="tinygrid.io",
                company_name="TinyGrid",
                mapped_department="Engineering",
                employee_count=15,
                match_status="missing_contact",
            ))

        gaps = op.build_company_dept_gaps(rows)
        self.assertEqual(
            [(g["domain"], g["department"], g["open_jobs_count"]) for g in gaps],
            [
                ("assystem.com", "Engineering", 612),
                ("afry.com", "Civil Engineering", 25),
                ("tinygrid.io", "Engineering", 3),
                ("", "Operations", 5),
            ],
        )
        self.assertEqual(gaps[0]["employees_display"], "7000-8000")
        self.assertIsNone(gaps[0]["employee_count"])
        self.assertEqual(gaps[0]["size_bucket"], "30+")
        self.assertEqual(gaps[3]["gap_type"], "no_domain")

        all_dept = op.build_company_dept_gaps(rows, only_gaps=False)
        self.assertEqual(len(all_dept), 5)
        covered = [g for g in all_dept if not g["is_gap"]]
        self.assertEqual(len(covered), 1)
        self.assertEqual(covered[0]["domain"], "afry.com")
        self.assertEqual(covered[0]["department"], "Electrical Engineering")
        self.assertEqual(covered[0]["gap_type"], "covered")
        self.assertEqual(covered[0]["verified_contacts_count"], 1)

    def test_csv_formula_injection_escaping_and_default_exclusion(self):
        rows = [
            _job_row(
                job_id=1,
                domain="safe.io",
                company_name="=cmd|' /C calc'!A0",
                employee_count=10,
                target_role="founder",
                best_email="alex@safe.io",
                best_contact_name="  +HYPERLINK(\"http://evil\")",
                best_contact_title="-1+1 Founder",
                title="@SUM(1,1) Engineer",
                best_linkedin_url="javascript:alert(1)",
                job_url="https://safe.io/jobs/1",
                email_status="verified",
                match_status="matched",
                match_evidence="Founder · javascript:alert(2) · https://safe.io/team",
            ),
            _job_row(
                job_id=2,
                domain="safe.io",
                company_name="Safe IO",
                employee_count=10,
                target_role="founder",
                best_email="secret-restricted@safe.io",
                best_contact_name="Hidden Person",
                best_contact_title="Founder",
                email_status="verified",
                match_status="matched",
                outreach_restricted=True,
            ),
        ]
        # Pass rollup_people() (which includes restricted rows) directly to exporters.
        rolled = op.rollup_people(rows)
        with tempfile.TemporaryDirectory() as tmp:
            p_csv = Path(tmp) / "priority.csv"
            g_csv = Path(tmp) / "gaps.csv"
            written = op.write_priority_csv(rolled, p_csv)
            self.assertEqual(written, 1)
            with p_csv.open(encoding="utf-8", newline="") as f:
                data = list(csv.DictReader(f))
            self.assertEqual(len(data), 1)
            out = data[0]
            self.assertEqual(out["email"], "alex@safe.io")
            self.assertTrue(out["company_name"].startswith("'="))
            self.assertTrue(out["contact_name"].startswith("'+HYPERLINK"))
            self.assertTrue(out["contact_title"].startswith("'-1+1"))
            self.assertTrue(out["sample_job_titles"].startswith("'@SUM"))
            self.assertEqual(out["linkedin_url"], "")
            self.assertEqual(out["source_urls"], "https://safe.io/team")
            self.assertNotIn("secret-restricted@safe.io", p_csv.read_text(encoding="utf-8"))

            # Direct write_priority_csv also neutralizes bare tab/CR formula prefixes.
            tab_csv = Path(tmp) / "tab.csv"
            op.write_priority_csv(
                [{"company_name": "\t=1+1", "contact_name": "\r+2", "priority_tier": "P1_startup_verified_founder", "actionable": True}],
                tab_csv,
            )
            with tab_csv.open(encoding="utf-8", newline="") as f:
                tdata = list(csv.DictReader(f))
            self.assertEqual(tdata[0]["company_name"], "'\t=1+1")
            self.assertEqual(tdata[0]["contact_name"], "'\r+2")

            gaps = op.build_company_dept_gaps(rows)
            written_gaps = op.write_priority_gaps_csv(gaps, g_csv)
            self.assertEqual(written_gaps, 0)
            # An uncontacted row carrying a formula prefix gets escaped in gaps CSV.
            gap_formula_rows = [_job_row(job_id=9, domain="evil.io", company_name="=cmd|' /C calc'!A0", match_status="missing_contact")]
            written_gaps = op.write_priority_gaps_csv(op.build_company_dept_gaps(gap_formula_rows), g_csv)
            self.assertEqual(written_gaps, 1)
            with g_csv.open(encoding="utf-8", newline="") as f:
                gdata = list(csv.DictReader(f))
            self.assertTrue(gdata[0]["company_name"].startswith("'="))

            # Zoho formatter also neutralizes formulas and excludes restricted rows.
            zoho_rows = op.format_priority_zoho_rows(rolled)
            self.assertEqual(len(zoho_rows), 1)
            self.assertTrue(zoho_rows[0]["Company"].startswith("'="))
            self.assertTrue(zoho_rows[0]["Contact Name"].startswith("'+HYPERLINK"))
            self.assertEqual(zoho_rows[0]["LinkedIn"], "")
            self.assertEqual(zoho_rows[0]["Open Jobs"], 1)
            self.assertEqual(zoho_rows[0]["Restricted"], "No")

    def test_summary_metrics_zero_pii_and_digest_warning(self):
        rows = [
            _job_row(
                job_id=1,
                domain="secretstartup.io",
                company_name="Secret Startup",
                employee_count=11,
                target_role="founder",
                best_email="alice.secret@secretstartup.io",
                best_contact_name="Alice Wonderland",
                best_contact_title="Co-Founder",
                email_status="verified",
                confidence="high",
                match_status="matched",
                best_linkedin_url="https://www.linkedin.com/in/alice-wonderland",
            ),
            _job_row(
                job_id=2,
                domain="bigco.com",
                company_name="BigCo",
                employee_count=900,
                best_email="recruiter.bob@bigco.com",
                best_contact_name="Bob Recruiter",
                best_contact_title="Senior Recruiter",
                email_status="verified",
                match_status="matched",
            ),
            _job_row(
                job_id=3,
                domain="gapco.com",
                company_name="GapCo",
                employee_count=500,
                mapped_department="Sales",
                match_status="missing_contact",
            ),
        ]
        rolled = op.rollup_people(rows)
        gaps = op.build_company_dept_gaps(rows)
        metrics = op.priority_summary_metrics(rolled, gaps)
        blob = json.dumps(metrics).lower()
        for forbidden in (
            "alice",
            "wonderland",
            "bob",
            "secretstartup",
            "bigco",
            "gapco",
            "@",
            "linkedin.com/in/",
        ):
            self.assertNotIn(forbidden, blob)
        self.assertEqual(metrics["actionable_count"], 1)
        self.assertEqual(metrics["excluded_count"], 1)
        self.assertEqual(metrics["recruiter_excluded_count"], 1)
        self.assertEqual(metrics["gap_summary"]["total_gaps"], 2)

        # Also works when passed raw job rows directly.
        raw_metrics = op.priority_summary_metrics(rows, gaps)
        self.assertEqual(raw_metrics["actionable_count"], 1)
        self.assertNotIn("@", json.dumps(raw_metrics))

        digest = op.render_digest_markdown(rolled, gaps, top_n=10)
        self.assertIn("PRIVATE / LOCAL ONLY", digest)
        self.assertIn("alice.secret@secretstartup.io", digest)
        self.assertNotIn("recruiter.bob@bigco.com", digest)
        self.assertIn("GapCo", digest)

    def test_linkedin_only_dedupe_by_name_and_domain_plus_floor_band(self):
        rows = [
            _job_row(
                job_id=1,
                domain="gridscale.io",
                company_name="GridScale",
                employee_count=None,
                employee_min=40,
                employee_max=5_000_000,
                headcount_source="listing_range",
                best_contact_name="Devon Ray",
                best_contact_title="VP Engineering",
                best_linkedin_url="https://www.linkedin.com/in/devon-ray",
                match_status="missing_contact",
            ),
            _job_row(
                job_id=2,
                domain="gridscale.io",
                company_name="GridScale",
                employee_count=None,
                employee_min=40,
                employee_max=5_000_000,
                headcount_source="listing_range",
                best_contact_name="  devon   ray ",
                best_contact_title="VP Engineering",
                best_linkedin_url="https://www.linkedin.com/in/devon-ray",
                match_status="missing_contact",
            ),
        ]
        queue = op.build_priority_queue(rows)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["open_jobs_count"], 2)
        self.assertEqual(queue[0]["employees_display"], "40+")
        self.assertIsNone(queue[0]["employee_count"])
        self.assertEqual(queue[0]["priority_tier"], "P8_linkedin_lead")
        self.assertEqual(queue[0]["channel"], "linkedin")

    def test_conflicting_headcount_across_30_becomes_unknown(self):
        rows = [
            _job_row(
                job_id=1,
                domain="split.io",
                company_name="Split IO",
                employee_count=15,
                target_role="founder",
                best_email="sam@split.io",
                best_contact_name="Sam Split",
                best_contact_title="Founder",
                email_status="verified",
                match_status="matched",
            ),
            _job_row(
                job_id=2,
                domain="split.io",
                company_name="Split IO",
                employee_count=120,
                target_role="hiring_manager",
                best_email="kim@split.io",
                best_contact_name="Kim Split",
                best_contact_title="Hiring Manager",
                email_status="verified",
                match_status="matched",
            ),
        ]
        self.assertEqual(op.build_priority_queue(rows), [])
        audited = op.rollup_people(rows)
        self.assertEqual(len(audited), 2)
        for row in audited:
            self.assertEqual(row["size_bucket"], "unknown")
            self.assertEqual(row["headcount_source"], "conflict")
            self.assertEqual(row["priority_tier"], "P9_needs_research")

        gaps = op.build_company_dept_gaps(rows)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["gap_type"], "headcount_conflict")
        self.assertEqual(gaps[0]["actionable_contacts_count"], 2)
        self.assertEqual(gaps[0]["verified_contacts_count"], 2)
        metrics = op.priority_summary_metrics(audited, gaps)
        self.assertEqual(metrics["gap_summary"]["headcount_conflict"], 1)

        # Upstream rows already stamped headcount_source="conflict" must also emit gap_type="headcount_conflict".
        upstream_conflict = [
            _job_row(
                job_id=20,
                domain="upconflict.io",
                company_name="UpConflict IO",
                employee_count=None,
                size_bucket="unknown",
                target_role="unknown",
                headcount_source="conflict",
                match_status="missing_headcount",
            ),
            # Even with a stale size_bucket/employee_count on a sibling row, conflict wins.
            _job_row(
                job_id=21,
                domain="upconflict.io",
                company_name="UpConflict IO",
                employee_count=12,
                size_bucket="startup_lt30",
                target_role="founder",
                headcount_source="wikidata",
                best_email="alex@upconflict.io",
                best_contact_name="Alex Up",
                best_contact_title="Founder",
                email_status="verified",
                match_status="matched",
            ),
        ]
        self.assertEqual(op.build_priority_queue(upstream_conflict), [])
        up_gaps = op.build_company_dept_gaps(upstream_conflict)
        self.assertEqual(len(up_gaps), 1)
        self.assertEqual(up_gaps[0]["gap_type"], "headcount_conflict")
        self.assertTrue(up_gaps[0]["is_gap"])
        self.assertEqual(up_gaps[0]["actionable_contacts_count"], 1)
        self.assertEqual(op.priority_summary_metrics(upstream_conflict, up_gaps)["gap_summary"]["headcount_conflict"], 1)

    def test_linkedin_role_gate_and_best_email_status_input(self):
        rows = [
            # Blank title and non-manager title on 30+ must NOT become P8 or suppress dept gap.
            _job_row(
                job_id=1,
                domain="nonmgr.com",
                company_name="NonMgr Corp",
                employee_count=400,
                mapped_department="Engineering",
                best_contact_name="Taylor Blank",
                best_contact_title="",
                best_linkedin_url="https://www.linkedin.com/in/taylor-blank",
                match_status="missing_contact",
            ),
            _job_row(
                job_id=2,
                domain="nonmgr.com",
                company_name="NonMgr Corp",
                employee_count=400,
                mapped_department="Engineering",
                best_contact_name="Jordan Dev",
                best_contact_title="Senior Software Engineer",
                best_linkedin_url="https://www.linkedin.com/in/jordan-dev",
                match_status="missing_contact",
            ),
            # Valid dept head on 30+ passes P8.
            _job_row(
                job_id=3,
                domain="validmgr.com",
                company_name="ValidMgr Corp",
                employee_count=400,
                mapped_department="Engineering",
                best_contact_name="Morgan Head",
                best_contact_title="Head of Engineering",
                best_linkedin_url="https://www.linkedin.com/in/morgan-head",
                match_status="missing_contact",
            ),
            # Pre-normalized row supplying best_email_status="invalid" must stay excluded.
            _job_row(
                job_id=4,
                domain="preroll.io",
                company_name="PreRoll IO",
                employee_count=10,
                target_role="founder",
                best_email="nora@preroll.io",
                best_contact_name="Nora Key",
                best_contact_title="Founder",
                email_status=None,
                best_email_status="invalid",
                match_status="matched",
            ),
            # Pre-normalized row supplying best_email_status="verified" ranks P1.
            _job_row(
                job_id=5,
                domain="preroll2.io",
                company_name="PreRoll Two",
                employee_count=10,
                target_role="founder",
                best_email="eli@preroll2.io",
                best_contact_name="Eli Key",
                best_contact_title="Founder",
                email_status=None,
                best_email_status="verified",
                match_status="matched",
            ),
        ]
        queue = op.build_priority_queue(rows)
        self.assertEqual([r["contact_name"] for r in queue], ["Eli Key", "Morgan Head"])
        self.assertEqual([r["priority_tier"] for r in queue], ["P1_startup_verified_founder", "P8_linkedin_lead"])

        audited = {r["email"] or r["contact_name"]: r for r in op.rollup_people(rows)}
        self.assertEqual(audited["Taylor Blank"]["priority_tier"], "P9_needs_research")
        self.assertEqual(audited["Jordan Dev"]["priority_tier"], "P9_needs_research")
        self.assertEqual(audited["nora@preroll.io"]["priority_tier"], "EXCLUDED_invalid")

        # nonmgr.com remains a gap because neither LinkedIn lead is a target role; validmgr.com is suppressed.
        gaps = op.build_company_dept_gaps(rows)
        gap_domains = {g["domain"] for g in gaps}
        self.assertIn("nonmgr.com", gap_domains)
        self.assertNotIn("validmgr.com", gap_domains)

    def test_job_export_csv_shape_and_empty_inputs(self):
        self.assertEqual(op.build_priority_queue([]), [])
        self.assertEqual(op.build_company_dept_gaps([]), [])
        empty_metrics = op.priority_summary_metrics([], [])
        self.assertEqual(empty_metrics["total_people_rows"], 0)
        self.assertEqual(empty_metrics["gap_summary"]["total_gaps"], 0)

        # Simulate outreach_exports.job_export() field names (job_title, primary_*, primary_email_verified, restricted).
        exported = [
            {
                "source_table": "jobs_sustain",
                "job_id": 42,
                "contact_index": 1,
                "job_title": "Grid Engineer",
                "department": "Electrical Engineering",
                "job_url": "https://tinygrid.se/jobs/42",
                "published_at": "2026-12-28",
                "company_name": "TinyGrid AB",
                "domain": "tinygrid.se",
                "employee_count": 18,
                "headcount_source": "site_claim",
                "target_role": "founder",
                "primary_name": "Maja Ek",
                "primary_title": "Co-Founder",
                "primary_email": "maja@tinygrid.se",
                "primary_email_verified": "verified",
                "source_provider": "site_crawl",
                "confidence": "high",
                "match_status": "matched",
                "match_evidence": "Co-Founder · https://tinygrid.se/team",
                "restricted": False,
            }
        ]
        queue = op.build_priority_queue(exported)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["email"], "maja@tinygrid.se")
        self.assertEqual(queue[0]["contact_title"], "Co-Founder")
        self.assertEqual(queue[0]["sample_job_titles"], ["Grid Engineer"])
        self.assertEqual(queue[0]["source_urls"], ["https://tinygrid.se/team"])
        self.assertEqual(queue[0]["priority_tier"], "P1_startup_verified_founder")

    def test_dept_gap_rejects_wrong_country_lead_and_rollup_merges_linkedin_profile(self):
        wrong_country = [
            _job_row(
                job_id=1,
                domain="scoped.io",
                company_name="Scoped IO",
                mapped_department="Electrical Engineering",
                location="Stockholm, Sweden",
                employee_count=200,
                review_email="hans@scoped.io",
                review_name="Hans Berg",
                review_title="Head of Electrical Engineering, Germany",
                email_status="verified",
                match_status="department_lead",
            ),
            _job_row(
                job_id=2,
                domain="scoped.io",
                company_name="Scoped IO",
                mapped_department="Civil Engineering",
                location="Stockholm, Sweden",
                employee_count=200,
                best_contact_name="Greta Lind",
                best_contact_title="Head of Civil Engineering, India",
                best_linkedin_url="https://www.linkedin.com/in/greta-lind",
                match_status="missing_contact",
            ),
        ]
        gaps = op.build_company_dept_gaps(wrong_country)
        self.assertEqual(
            {(g["domain"], g["department"]) for g in gaps},
            {("scoped.io", "Electrical Engineering"), ("scoped.io", "Civil Engineering")},
        )

        # Unique name+domain email row absorbs LinkedIn-only profile row for the same person.
        pair = [
            _job_row(
                job_id=10,
                domain="merge.io",
                company_name="Merge IO",
                mapped_department="Engineering",
                employee_count=200,
                review_email="alice@merge.io",
                review_name="Alice Martin",
                review_title="Head of Engineering",
                email_status="verified",
                match_status="department_lead",
            ),
            _job_row(
                job_id=11,
                domain="merge.io",
                company_name="Merge IO",
                mapped_department="Operations",
                employee_count=200,
                best_contact_name="Alice Martin",
                best_contact_title="VP Engineering",
                best_linkedin_url="https://www.linkedin.com/in/alice-martin",
                match_status="missing_contact",
            ),
        ]
        rolled = op.rollup_people(pair)
        self.assertEqual(len(rolled), 1)
        self.assertEqual(rolled[0]["email"], "alice@merge.io")
        self.assertEqual(rolled[0]["linkedin_url"], "https://www.linkedin.com/in/alice-martin")
        self.assertEqual(rolled[0]["open_jobs_count"], 2)
        self.assertEqual(rolled[0]["departments"], ["Engineering", "Operations"])

        # Ambiguous (two different emails sharing one name at a domain) must NOT merge.
        ambig = [
            *pair,
            _job_row(
                job_id=12,
                domain="merge.io",
                company_name="Merge IO",
                employee_count=200,
                review_email="alice2@merge.io",
                review_name="Alice Martin",
                review_title="Head of Sales",
                email_status="verified",
                match_status="department_lead",
            ),
        ]
        self.assertEqual(len(op.rollup_people(ambig)), 3)

    def test_linkedin_dept_gate_freshness_tiebreak_and_nfkd_merge(self):
        # LinkedIn-only Head of Legal must NOT clear an Engineering gap.
        rows = [
            _job_row(
                job_id=1, domain="grid.io", company_name="Grid", title="Electrical Engineer",
                mapped_department="Engineering", employee_count=400, size_bucket="enterprise_gt300",
                target_role="hiring_manager", match_status="missing_contact",
            ),
            _job_row(
                job_id=2, domain="grid.io", company_name="Grid", title="Electrical Engineer",
                mapped_department="Engineering", employee_count=400, size_bucket="enterprise_gt300",
                target_role="hiring_manager", match_status="missing_contact",
                best_contact_name="Pat Legal", best_contact_title="Head of Legal",
                best_linkedin_url="https://www.linkedin.com/in/pat-legal",
            ),
        ]
        gaps = op.build_company_dept_gaps(rows)
        self.assertTrue(any(g["is_gap"] and g["domain"] == "grid.io" for g in gaps))
        # Freshness breaks ties cleanly inside the same tier.
        fresh_rows = [
            _job_row(
                job_id=10, domain="old.io", company_name="OldCo", title="Engineer",
                employee_count=10, target_role="founder", best_email="a@old.io",
                best_contact_name="Ada Old", best_contact_title="Founder",
                email_status="verified", match_status="matched", published_at="2026-08-01",
            ),
            _job_row(
                job_id=11, domain="new.io", company_name="NewCo", title="Engineer",
                employee_count=10, target_role="founder", best_email="a@new.io",
                best_contact_name="Ada New", best_contact_title="Founder",
                email_status="verified", match_status="matched", published_at="2026-12-30",
            ),
        ]
        q = op.build_priority_queue(fresh_rows)
        self.assertEqual([r["domain"] for r in q], ["new.io", "old.io"])
        # NFKD diacritic folding merges LinkedIn-only row with email row.
        merged_rows = [
            _job_row(
                job_id=20, domain="nord.se", company_name="Nord", title="Engineer",
                employee_count=10, target_role="founder", best_email="asa@nord.se",
                best_contact_name="Asa Lind", best_contact_title="Founder",
                email_status="verified", match_status="matched",
            ),
            _job_row(
                job_id=21, domain="nord.se", company_name="Nord", title="Engineer",
                employee_count=10, target_role="founder",
                best_contact_name="Åsa Lind", best_contact_title="Founder",
                best_linkedin_url="https://www.linkedin.com/in/asa-lind",
            ),
        ]
        mq = op.build_priority_queue(merged_rows)
        self.assertEqual(len(mq), 1)
        self.assertEqual(mq[0]["linkedin_url"], "https://www.linkedin.com/in/asa-lind")


if __name__ == "__main__":
    unittest.main()
