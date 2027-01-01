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


def test_nonvalid_and_unusable_finds_are_recorded_once(monkeypatch):
    monkeypatch.setattr("getprospect.time.sleep", lambda _s: None)
    cases = [
        ("accept_all", "alice@northgrid.io", {}, "getprospect_misses"),
        ("invalid", "alice@northgrid.io", {}, "getprospect_misses"),
        ("valid", "alice@unrelated.com", {}, "getprospect_skipped"),
        ("valid", "alice@northgrid.io", {"discovery": {"blocked_emails": ["alice@northgrid.io"]}}, "getprospect_skipped"),
        ("valid", "alice@northgrid.io", {"discovery": {"checks": {"alice@northgrid.io": "invalid"}}}, "getprospect_skipped"),
    ]
    for status, email, extra, bucket in cases:
        domain = "northgrid.io"
        companies = {domain: {"domain": domain, "employee_count": 100, "mx_valid": True, **extra}}
        jd = {"source_table": "test", "job_id": 1, "updated_at": "2026-12-31", "domain": domain,
              "manager_names": ["Alice Martin"], "candidates": []}
        job = {"title": "Software Engineer", "department": "Engineering"}
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {
            "success": True, "data": {"status": status, "email": email},
        }
        client = GetProspect("test", session)
        for _ in range(2):
            backfill(client, {domain: {"openings": [(job, jd)]}}, companies, set(),
                     lambda patch, old: {**old, **patch}, None)
        assert session.post.call_count == 1, (status, email, extra)
        disc = companies[domain]["discovery"]
        assert "alice martin" in disc[bucket], (status, email, extra, disc)
        if bucket == "getprospect_skipped":
            assert "alice martin" not in (disc.get("getprospect_misses") or {})
        assert not companies[domain].get("alt_contacts")
        assert client.stats["getprospect_valid"] == 0


def test_verify_requires_mx_valid_for_same_host_but_allows_subdomain():
    domain = "northgrid.io"
    job = {"title": "Software Engineer", "department": "Engineering"}
    for mx_valid, email, expected_calls in (
        (None, "alice@northgrid.io", 0),
        (False, "alice@northgrid.io", 0),
        (None, "alice@eng.northgrid.io", 1),
        (True, "alice@northgrid.io", 1),
    ):
        cand = {**manager, "email": email, "email_status": "unverified"}
        jd = {"source_table": "test", "job_id": 1, "updated_at": "2026-12-31", "domain": domain,
              "manager_names": [], "candidates": [cand]}
        companies = {domain: {"domain": domain, "employee_count": 100, "mx_valid": mx_valid}}
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {
            "success": True, "data": {"status": "valid", "email": email},
        }
        client = GetProspect("test", session)
        backfill(client, {domain: {"openings": [(job, jd)]}}, companies, set(),
                 lambda patch, old: {**old, **patch}, None)
        assert session.post.call_count == expected_calls, (mx_valid, email)


def test_datagma_falls_back_to_enrow_verify_when_primary_verify_unavailable(monkeypatch):
    monkeypatch.setattr("getprospect.time.sleep", lambda _s: None)
    usage = Mock()
    usage.reserve.return_value = True
    session = Mock()

    def fake_get(url, **kw):
        resp = Mock(status_code=200)
        if "datagma" in url:
            resp.json.return_value = {"data": {"email": "alice@northgrid.io"}}
        else:
            resp.json.return_value = {"result": {"email": "alice@northgrid.io", "qualification": "valid"}}
        return resp

    def fake_post(url, **kw):
        resp = Mock(status_code=200)
        resp.json.return_value = {"id": "job-1", "result": {"email": "alice@northgrid.io", "qualification": "valid"}}
        return resp

    session.get.side_effect = fake_get
    session.post.side_effect = fake_post
    client = GetProspect("test", session, usage=usage, env={"DATAGMA_API_KEY": "d", "ENROW_API_KEY": "e"})
    client.remaining["verify"] = 0
    client._enrow = Mock(side_effect=lambda action, payload, key: (
        ("alice@northgrid.io", "valid") if action == "verify" else None
    ))
    found = client.lookup("find", {"full_name": "Alice Martin", "domain": "northgrid.io"}, None)
    assert found == ("alice@northgrid.io", "valid")
    assert client.source == "datagma"
    assert client.stats["enrow_verify_attempts"] == 1


def test_minelead_skips_single_word_name_without_poisoning_provider():
    usage = Mock()
    usage.reserve.return_value = True
    session = Mock()
    client = GetProspect("test", session, usage=usage, env={"MINELEAD_API_KEY": "m"})
    client.remaining["find"] = 0
    assert client._candidate("minelead", {"full_name": "Prince", "domain": "northgrid.io"}, "m") is None
    assert client.lookup("find", {"full_name": "Prince", "domain": "northgrid.io"}, None) is None
    assert "minelead" not in client.stopped
    usage.reserve.assert_not_called()
    session.get.assert_not_called()


def test_datagma_skipped_without_verifier_and_transient_error_keeps_quota():
    usage = Mock()
    usage.reserve.return_value = True
    session = Mock()
    session.post.side_effect = [Mock(status_code=503), Mock(status_code=200, json=lambda: {
        "success": True, "data": {"status": "valid", "email": "alice@northgrid.io"}})]
    client = GetProspect("test", session, usage=usage, env={"DATAGMA_API_KEY": "d"})
    client.remaining["find"] = 0
    client.remaining["verify"] = 0
    assert client.lookup("find", {"full_name": "Alice Martin", "domain": "northgrid.io"}, None) is None
    assert client.stats["datagma_skipped_no_verifier"] == 1
    usage.reserve.assert_not_called()

    client.remaining["verify"] = 2
    assert client._primary("verify", {"email": "alice@northgrid.io"}, None) is None
    assert client.remaining["verify"] == 1
    assert client._primary("verify", {"email": "alice@northgrid.io"}, None) == ("alice@northgrid.io", "valid")


def test_rolling_miss_ttl_and_legacy_month_compat():
    from datetime import datetime, timezone
    from getprospect import _is_recent_miss

    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert _is_recent_miss("2026-12", now) is True
    assert _is_recent_miss("2026-09", now) is False
    assert _is_recent_miss("2026-12-20T00:00:00+00:00", now) is True
    assert _is_recent_miss("2026-10-01T00:00:00+00:00", now) is False


def test_find_accepts_subdomain_and_prioritizes_by_jobs_30d():
    domain_lo, domain_hi = "small.io", "big.io"
    job = {"title": "Software Engineer", "department": "Engineering"}
    companies = {
        domain_lo: {"domain": domain_lo, "employee_count": 100, "mx_valid": True},
        domain_hi: {"domain": domain_hi, "employee_count": 100, "mx_valid": True},
    }
    groups = {
        domain_lo: {"jobs_30d": 1, "openings": [(job, {
            "source_table": "t", "job_id": 1, "updated_at": "2027-01-01", "domain": domain_lo,
            "manager_names": ["Bob Low"], "candidates": []})]},
        domain_hi: {"jobs_30d": 12, "openings": [(job, {
            "source_table": "t", "job_id": 2, "updated_at": "2027-01-01", "domain": domain_hi,
            "manager_names": ["Alice High"], "candidates": []})]},
    }
    seen_names = []
    session = Mock()

    def post(url, **kw):
        name = kw["json"]["data"]["full_name"]
        seen_names.append(name)
        email = "alice@eu.big.io" if "Alice" in name else "bob@small.io"
        return Mock(status_code=200, json=lambda: {"success": True, "data": {"status": "valid", "email": email}})

    session.post.side_effect = post
    client = GetProspect("test", session)
    client.remaining["find"] = 1
    backfill(client, groups, companies, set(), lambda patch, old: {**old, **patch}, None)
    assert seen_names == ["Alice High"]
    assert companies[domain_hi]["alt_contacts"][0]["email"] == "alice@eu.big.io"


def test_verify_review_unknown_runs_before_find_and_no_double_verify(monkeypatch):
    monkeypatch.setattr("getprospect.time.sleep", lambda _s: None)
    # 1. review_role unknown email on subdomain is verified BEFORE find runs.
    domain = "northgrid.io"
    job = {"title": "Software Engineer", "department": "Engineering"}
    rev_cand = {
        "name": "Eve Review", "provider": "site_crawl", "title": "Head of Engineering",
        "email": "eve@eu.northgrid.io", "email_status": "unknown",
    }
    jd = {"source_table": "t", "job_id": 1, "updated_at": "2027-01-01", "domain": domain,
          "manager_names": ["Alice Find"], "candidates": [rev_cand]}
    companies = {domain: {
        "domain": domain, "employee_count": 100, "mx_valid": True,
        "alt_contacts": [{"name": "Alice Find", "title": "Hiring Manager", "linkedin_url": "https://linkedin.com/in/alice"}],
    }}
    calls = []
    session = Mock()

    def post(url, **kw):
        action = url.rsplit("/", 1)[-1]
        data = kw["json"]["data"]
        calls.append((action, data))
        if action == "verify":
            return Mock(status_code=200, json=lambda: {"success": True, "data": {"status": "valid", "email": data["email"]}})
        return Mock(status_code=200, json=lambda: {"success": True, "data": {"status": "valid", "email": "alice@northgrid.io"}})

    session.post.side_effect = post
    client = GetProspect("test", session)
    backfill(client, {domain: {"openings": [(job, jd)]}}, companies, set(),
             lambda patch, old: {**old, **patch}, None)
    assert [c[0] for c in calls] == ["verify", "find"]
    assert calls[0][1] == {"email": "eve@eu.northgrid.io"}
    # Existing email-less alt_contact merged in place instead of duplicated.
    alts = companies[domain]["alt_contacts"]
    assert len(alts) == 1
    assert alts[0]["email"] == "alice@northgrid.io"
    assert alts[0]["linkedin_url"] == "https://linkedin.com/in/alice"

    # 2. Primary accept_all find is NOT re-verified via GetProspect verify when datagma/minelead return the same email.
    usage = Mock()
    usage.reserve.return_value = True
    s2 = Mock()
    s2.post.return_value = Mock(status_code=200, json=lambda: {
        "success": True, "data": {"status": "accept_all", "email": "alice@northgrid.io"},
    })
    s2.get.return_value = Mock(status_code=200, json=lambda: {"data": {"email": "alice@northgrid.io"}})
    c2 = GetProspect("test", s2, usage=usage, env={"DATAGMA_API_KEY": "d", "MINELEAD_API_KEY": "m"})
    c2.lookup("find", {"full_name": "Alice Martin", "domain": "northgrid.io"}, None)
    assert s2.post.call_count == 1
    assert c2.stats["verify_attempts"] == 0
