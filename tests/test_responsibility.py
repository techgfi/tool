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


def test_gap_rotation_keeps_other_offices_and_avoids_restricted_jobs():
    from contact_enrichment import _prepare_domain, _gap_domains
    from datetime import datetime, timezone
    jobs = [(review(department="Electrical Engineering", location=city), {"restricted": city == "Berlin"})
            for city in ("Stockholm", "Oslo", "Berlin")]
    info = {"openings": jobs}
    company = dict(domain="northgrid.io", employee_count=800, primary_name="Alice Martin",
                   primary_email="alice@northgrid.io", primary_title="Head of Electrical Engineering, Stockholm",
                   primary_email_verified="verified", source_provider="site_crawl")
    _prepare_domain(info, company)
    assert info["search_gaps"] == [jobs[1]]
    now = datetime.now(timezone.utc)
    assert _gap_domains({"northgrid.io": info}, now)
    company["discovery"] = {"rediscovered_at": now.isoformat()}
    assert not _gap_domains({"northgrid.io": info}, now)


def test_title_only_reporting_line_does_not_confirm_another_contact():
    jd = extract_jd_contacts("Report to the Director of Engineering, contact Alice Martin alice@northgrid.io",
                             "northgrid.io")
    assert jd["candidates"][0]["title"] == "Job contact"


def test_blocked_email_on_later_opening_keeps_gap_and_listing_title_dedupes_case():
    from contact_enrichment import _prepare_domain
    from contact_matching import listing_title
    jobs = [(review(department="Electrical Engineering", location="Stockholm"), {}),
            (review(department="Electrical Engineering", location="Oslo"), {"blocked_emails": {"alice@northgrid.io"}})]
    info = {"openings": jobs}
    company = dict(domain="northgrid.io", employee_count=800, primary_name="Alice Martin",
                   primary_email="alice@northgrid.io", primary_title="Head of Electrical Engineering, Stockholm",
                   primary_email_verified="verified", source_provider="site_crawl")
    _prepare_domain(info, company)
    assert info["blocked_emails"] == {"alice@northgrid.io"}
    assert info["search_gaps"] == jobs
    assert listing_title("Head of Electrical Engineering / head of electrical engineering", "Head of") == (
        "Head of Electrical Engineering"
    )


def test_web_only_refresh_does_not_stamp_rediscovered_when_no_queries_ran():
    from contact_enrichment import _run_enrichment_core
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    job = review(job_id=42, source_table="jobs", company_website="https://northgrid.io",
                 department="Electrical Engineering", location="Stockholm, Sweden",
                 updated_at=now.isoformat())
    company = dict(domain="northgrid.io", employee_count=800, mx_valid=True,
                   source_provider="site_crawl", enriched_at=now.isoformat(),
                   discovery={"search_cursor": 0, "rediscovered_at": "2026-01-01T00:00:00+00:00"})
    class DummyUsage:
        attempts = {}
        errors = ()

        def reserve(self, *_args, **_kwargs):
            return False
    with patch("contact_enrichment.discover_web_contacts", return_value={
        "queries_run": [], "people": [], "emails": [], "excluded_people": [],
        "source_urls": [], "statuses": {"tinysearch": "budget_exhausted"},
    }) as mock_web, patch("contact_enrichment.check_mx", return_value=True):
        rows, _, _ = _run_enrichment_core(
            [job], {("jobs", 42): "Electrical Engineer in Stockholm."}, [company],
            dry_run=False, skip_site_crawl=True, skip_wikidata=True, skip_free_headcount=True,
            skip_llm=True, usage=DummyUsage(), now=now,
        )
    assert mock_web.called
    assert rows[0]["discovery"]["rediscovered_at"] == "2026-01-01T00:00:00+00:00"


def test_named_supervisor_and_trailing_reporting_clause_preserved():
    jd_sup = extract_jd_contacts(
        "You will report to the VP of Engineering, Alice Martin (alice@northgrid.io)",
        "northgrid.io",
    )
    assert jd_sup["manager_names"] == ["Alice Martin"]
    assert jd_sup["reporting_titles"] == ["VP of Engineering"]
    assert jd_sup["candidates"][0]["title"] == "Reporting Manager"

    jd_lead = extract_jd_contacts(
        "Alice Martin, Head of Electrical Engineering, reporting to VP Operations, alice@northgrid.io",
        "northgrid.io",
    )
    assert jd_lead["candidates"][0]["title"] == "Head of Electrical Engineering (job listing)"

    from contact_matching import listing_title
    assert listing_title(
        "Alice Martin, Head of Electrical Engineering, reporting to VP Operations",
        "Head of",
    ) == "Head of Electrical Engineering"

    jd_apos = extract_jd_contacts(
        "Report to the VP of Engineering, Liam O'Connor (liam@northgrid.io)",
        "northgrid.io",
    )
    assert jd_apos["manager_names"] == ["Liam O'Connor"]
    assert jd_apos["reporting_titles"] == ["VP of Engineering"]


def test_small_company_founder_ranges_and_cto_discipline_round_trip():
    from contact_matching import department_match, small_company_founder
    range_co = dict(domain="northgrid.io", employee_count=None, employee_min=40, employee_max=80,
                    headcount_source="reported_range", mx_valid=True,
                    primary_name="Alice Martin", primary_title="Founder",
                    primary_email="alice@northgrid.io", primary_email_verified="verified",
                    source_provider="site_crawl")
    assert small_company_founder("Founder", range_co) is True
    assert small_company_founder("Founder", {"employee_count": "30-100"}) is False
    assert small_company_founder("Founder", dict(range_co, employee_min=20, employee_max=80)) is False
    decision = select_job_contact(review(), {"domain": range_co["domain"]}, range_co)
    assert decision["match_status"] == "department_lead"
    fit = inferred_fit(review(
        employee_count=None, employee_min=40, employee_max=80,
        headcount_source="reported_range", review_title="Founder, Nordics",
    ))
    assert fit and fit[0] == 75
    plain_founder_fit = inferred_fit(review(
        employee_count=None, employee_min=40, employee_max=80,
        headcount_source="reported_range", review_title="Founder",
    ))
    assert plain_founder_fit and plain_founder_fit[0] == 60

    co_60 = {"employee_count": 60}
    co_500 = {"employee_count": 500}
    assert department_match("CTO", ["Electrical Engineering"], company=co_60) is True
    assert department_match("Head of Engineering", ["Electrical Engineering"], company=co_60) is True
    assert department_match("CTO", ["Electrical Engineering"], company=co_500) is False
    assert department_match("CTO", ["Electrical Engineering"]) is False
    assert department_match("Head of Mechanical Engineering", ["Electrical Engineering"], company=co_60) is False
    assert search_plan("Northgrid", [(review(location="Oslo"), {})], "30-100")


def test_scope_match_aliases_suffixes_regions_and_conflicts():
    from responsibility import scope_match
    cases = [
        ("Head of Engineering, UK", "London, United Kingdom", True),
        ("Head of Engineering, United Kingdom", "Manchester, UK", True),
        ("Head of Engineering, US", "Austin, United States", True),
        ("Head of Engineering, SE", "Stockholm, Sweden", True),
        ("Head of Engineering, Deutschland", "Berlin, Germany", True),
        ("Head of Engineering, Copenhagen", "Copenhagen - Hybrid", True),
        ("Head of Engineering, Stockholm", "Stockholm (Remote)", True),
        ("Head of Engineering, DACH", "Munich, Germany", True),
        ("Head of Engineering, Europe", "Paris, France", True),
        ("Head of Engineering, EMEA", "Dubai, UAE", True),
        ("Head of Engineering, India", "Berlin, Germany", None),
        ("Head of Engineering, DACH", "Stockholm, Sweden", None),
        ("Head of Engineering, United States", "London, UK", None),
        ("Head of Engineering, APAC", "Singapore", True),
        ("Global Head of Sustainability", "Stockholm, Sweden", True),
        ("Head of SE", "Berlin, Germany", False),
        ("Head of India Operations", "Bengaluru", True),
        ("Head of Engineering, CA", "San Francisco, US", False),
        ("Head of IT", "Berlin, Germany", False),
        ("Head of Engineering in Sweden", "Berlin, Germany", None),
    ]
    for title, location, expected in cases:
        assert scope_match(title, location) is expected, (title, location, expected)


def test_best_fits_keyed_by_email_and_domain_and_prefers_mapped_department():
    r_a = review(domain="alpha.io", review_email="lead@shared.io", review_name="Alice Martin",
                 email_status="verified", title="Technical Specialist", department="Operations",
                 mapped_department="Electrical Engineering")
    r_b = review(domain="beta.io", review_email="lead@shared.io", review_name="Bob Smith",
                 email_status="invalid", restricted=True)
    # Use domain-valid emails so inferred_fit accepts alpha.io while beta.io shares the email string.
    r_a["review_email"] = "alice@alpha.io"
    r_b["review_email"] = "alice@alpha.io"
    assert inferred_fit(r_a)[0] == 70
    fits = best_fits([r_a, r_b])
    assert ("alice@alpha.io", "alpha.io") in fits
    assert ("alice@alpha.io", "beta.io") not in fits
    assert "alice@alpha.io" not in fits
    # Initial / honorific variants for the same person do not veto each other.
    compat = best_fits([
        review(review_name="Alice Martin", review_title="Head of Electrical Engineering, Nordics"),
        review(job_id=43, review_name="Dr. A. Martin", review_title="Head of Electrical Engineering, Nordics"),
    ])
    assert ("alice@northgrid.io", "northgrid.io") in compat


def test_nordic_chef_and_team_leader_match_department_lead_and_inferred_fit():
    from contact_matching import department_match, role_category
    assert role_category("Marknadschef") == "dept_head"
    assert role_category("Ekonomichef") == "dept_head"
    assert role_category("IT-chef") == "dept_head"
    assert role_category("Team Leader") == "dept_head"
    assert role_category("Sous Chef") == "other"
    assert role_category("Personalchef") != "dept_head"
    assert department_match("Marknadschef", ["Marketing"]) is True
    assert department_match("Ekonomichef", ["Finance"]) is True
    assert department_match("IT-chef", ["IT"]) is True
    fit = inferred_fit(review(title="Growth Marketer", department="Marketing",
                              mapped_department="Marketing", review_title="Marknadschef"))
    assert fit and fit[0] == 70

