from unittest.mock import Mock

from contact_matching import select_job_contact
from getprospect import GetProspect, backfill


def run_batch(candidates, *, count=100, status="valid", email="alice@northgrid.io",
              managers=(), restricted=False, company=None, code=200):
    domain = "northgrid.io"
    company = company or {"domain": domain, "employee_count": count, "mx_valid": True}
    companies = {domain: company}
    jd = {"source_table": "test", "job_id": 1, "updated_at": "2026-12-31", "domain": domain,
          "manager_names": managers, "candidates": candidates}
    job = {"title": "Software Engineer", "department": "Engineering"}
    openings = [(job, jd), (job, dict(jd, job_id=2, restricted=restricted))]
    session = Mock()
    session.post.return_value.status_code = code
    session.post.return_value.json.return_value = {
        "success": status != "not_found", "data": {"status": status, "email": email},
    }
    client = GetProspect("test", session)
    backfill(client, {domain: {"openings": openings}}, companies, set(),
             lambda patch, old: {**old, **patch}, None)
    return session.post, companies[domain], select_job_contact(job, jd, companies[domain])


manager = {"name": "Alice Martin", "provider": "jd_direct", "title": "Hiring Manager",
           "email": "alice@northgrid.io", "email_status": "mx_valid"}


def test_verified_only_once_and_cached():
    post, company, decision = run_batch([manager])
    post.assert_called_once()
    assert post.call_args.kwargs["json"] == {"data": {"email": manager["email"]}}
    assert decision["primary_email_verified"] == "verified"
    assert run_batch([manager], company=company)[0].call_count == 0


def test_role_review_stays_review_and_restrictions_propagate():
    lead = dict(manager, title="Job contact (job listing)")
    post, _, decision = run_batch([lead])
    post.assert_called_once()
    assert decision["match_status"] == "job_lead" and not decision["primary_email"]
    assert decision["primary_email_verified"] == "verified"
    assert run_batch([manager], restricted=True)[0].call_count == 0


def test_finder_requires_exact_domain_and_existing_evidence():
    post, company, decision = run_batch([], managers=["Alice Martin"])
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["data"] == {"full_name": "Alice Martin", "domain": "northgrid.io"}
    assert decision["primary_email"] == manager["email"]
    assert decision["source_provider"] == "getprospect"
    assert run_batch([], company=company)[2]["primary_email"] is None
    assert not run_batch([], managers=["Alice Martin"], email="alice@unrelated.com")[2]["primary_email"]
    _, missed, _ = run_batch([], managers=["Alice Martin"], status="not_found")
    assert run_batch([], managers=["Alice Martin"], company=missed)[0].call_count == 0


def test_no_false_verification_on_uncertain_results():
    for options in ({"code": 429}, {"email": "bob@northgrid.io"}, {"status": "accept_all"},
                    {"status": "unknown"}, {"status": "invalid"}):
        _, _, decision = run_batch([manager], **options)
        assert decision["primary_email_verified"] != "verified"
    assert not run_batch([manager], status="invalid")[2]["primary_email"]


def test_backfill_updates_job_decision_inside_refresh_period(monkeypatch):
    import contact_enrichment as ce

    domain = "northgrid.io"
    company = {"domain": domain, "employee_count": 100, "mx_valid": True,
               "updated_at": "2026-12-30T00:00:00+00:00", "discovery": {}}
    job = {"source_table": "test", "job_id": 1, "id": 5, "title": "Software Engineer",
           "company_website": "https://northgrid.io", "company_name": "Northgrid"}
    monkeypatch.setattr(ce, "_should_process_domain", lambda *a, **kw: False)
    monkeypatch.setattr(ce, "extract_jd_contacts", lambda *a, **kw: {"candidates": [manager], "emails": [manager["email"]], "linkedin_urls": []})
    monkeypatch.setattr(ce, "_save_company", lambda db, patch, old: {**old, **patch})
    save = Mock(return_value=(1, 0))
    monkeypatch.setattr(ce, "_save_jobs", save)
    session = Mock()
    session.post.return_value.status_code = 200
    session.post.return_value.json.return_value = {
        "success": True, "data": {"status": "valid", "email": manager["email"]},
    }
    _, _, summary = ce._run_enrichment_core(
        [job], {}, {domain: company}, dry_run=False, skip_llm=True,
        db=Mock(), getprospect=GetProspect("test", session),
    )
    assert summary["getprospect"]["verify_valid"] == 1
    assert save.call_args.args[1][0]["outreach"]["primary_email_verified"] == "verified"


def test_wallet_preflight_caps_finds_and_stops_zero_balance_checks():
    session = Mock()
    session.get.return_value.status_code = 200
    session.get.return_value.json.return_value = {"data": {
        "email_search": {"available": 3}, "email_verification": {"available": 0}}}
    client = GetProspect("test", session)
    client.limit_to_available()
    assert client.remaining == {"find": 3, "verify": 0}
    assert client.lookup("verify", {"email": "alice@northgrid.io"}, None) is None
    session.post.assert_not_called()
