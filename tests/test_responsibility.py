from datetime import date
from unittest.mock import patch

from contact_matching import extract_jd_contacts, select_job_contact
from responsibility import best_fits, inferred_fit, search_plan
import zoho_sync as zs


def review(**changes):
    return dict(dict(domain="northgrid.io", company_name="Northgrid", source_table="jobs", job_id=42,
                     title="Electrical Engineer", job_url="https://northgrid.io/jobs/42",
                     target_role="hiring_manager", review_email="alice@northgrid.io",
                     review_name="Alice Martin", review_title="Head of Electrical Engineering",
                     match_status="department_lead", email_status="verified", location="Stockholm, Sweden",
                     match_evidence="Company team page", employee_count=510, headcount_source="apollo"), **changes)


def test_tiers_require_independent_evidence():
    assert inferred_fit(review())[0] == 70
    title = "Head of Electrical Engineering, Nordics"
    assert inferred_fit(review(review_title=title))[0] == 85
    assert inferred_fit(review(review_title=title, reporting_titles=[title]))[0] == 100
    for change in (dict(email_status="mx_valid"), dict(review_title="Head of Mechanical Engineering"),
                   dict(review_title="Electrical Engineering Manager, Germany"), dict(outreach_restricted=True),
                   dict(review_title="Former Head of Electrical Engineering"), dict(review_name=""),
                   dict(review_email="hello@northgrid.io"), dict(review_title="Recruiter"),
                   dict(review_email="alice@other.io"), dict(review_title="Manager (job listing)")):
        assert not inferred_fit(review(**change))
    for change in (dict(review_name="Peter Smith"), dict(email_status="invalid"), dict(restricted=True)):
        assert not best_fits([review(), review(**change)])


def test_reporting_title_and_search_rotation():
    jd = extract_jd_contacts("You will report directly to the Regional Director of Engineering, Nordics.")
    assert not jd["manager_names"]
    assert jd["reporting_titles"] == ["Regional Director of Engineering, Nordics"]
    jobs = [(review(title="Backend Developer"), jd), (review(location="Oslo"), {}),
            (review(title="Sales Executive", location="Paris"), {"restricted": True})]
    q = search_plan("Northgrid", jobs, 1800)
    assert "Regional Director of Engineering, Nordics" in q[0] and "Stockholm" in q[0]
    assert "Electrical Engineering" in q[1] and "Oslo" in q[1]
    assert all("Paris" not in line for line in q)
    assert search_plan("Northgrid", jobs, 1800, offset=2, limit=2) == q[2:4]
    for size, word in [(15, "Founder"), (60, "CTO"), (300, "Director of"),
                       (1000, "Regional Director"), (3000, "Business Unit")]:
        assert word in " ".join(search_plan("Northgrid", jobs[1:2], size))


def test_workspace_uses_one_opening_without_promoting_inference_to_verified():
    raw = [review(email_status="unknown", match_status="job_lead", review_title="Head of (job listing)",
                  match_evidence="Alice Martin, Head of Electrical Engineering")]
    with patch("contact_enrichment.load_raw_descriptions", return_value={
            ("jobs", 42): "You report to the Head of Electrical Engineering."}):
        zs._review_evidence(None, raw, {"northgrid.io": {"alice@northgrid.io": "verified"}})
    with patch.object(zs, "_write_view"), patch.object(zs, "_sheet_index", return_value={}):
        keep, stats = zs._sync_workspace(None, [], raw, zs._prepare_priority_rows(raw), {}, 50, date.today())
    row = keep[0][1]
    assert row["Tier"].startswith("B") and row["Score"] == 85
    assert row["Sample Job URL"] == raw[0]["job_url"]
    assert stats["eligible_verified"] == 0


def test_founder_at_60_is_only_review():
    company = dict(domain="northgrid.io", employee_count=60, mx_valid=True, primary_name="Alice Martin",
                   primary_email="alice@northgrid.io", primary_title="Founder", primary_email_verified="verified",
                   source_provider="site_crawl")
    decision = select_job_contact(review(), {"domain": company["domain"]}, company)
    assert decision["match_status"] == "department_lead" and not decision["primary_email"]
