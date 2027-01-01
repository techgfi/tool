"""Person-level outreach prioritization, deduplication, gap ranking, and safe exporters.

Pure Python, offline, zero side effects on import, and zero PII printed to stdout/logs.
Consumes rows from ``v_job_outreach_contacts``, ``job_contacts``, or ``outreach_exports.job_export``.
"""

from __future__ import annotations

import csv
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

from contact_matching import (
    _EXCLUDED_ROLE_RE,
    _RESTRICTED_RE,
    _clean_email,
    _clean_linkedin,
    _host_without_www,
    classify_size,
    company_size,
    department_match,
    is_boilerplate_email,
    is_generic_email,
    job_department,
    role_category,
    work_email,
)
from outreach_exports import _is_truthy, safe_http_url, spreadsheet_value
from responsibility import _canonical_name, scope_match

TIER_ORDER = (
    "P1_startup_verified_founder",
    "P4_hiring_manager_verified",
    "P2_startup_mx_founder",
    "P5_hiring_manager_mx",
    "P3_startup_review_founder",
    "P6_hiring_manager_review",
    "P7_dept_lead_review",
    "P8_linkedin_lead",
    "P9_needs_research",
    "EXCLUDED_restricted",
    "EXCLUDED_recruiter",
    "EXCLUDED_role",
    "EXCLUDED_generic",
    "EXCLUDED_domain",
    "EXCLUDED_invalid",
)

TIER_LABELS = {
    "P1_startup_verified_founder": "P1 · Startup verified founder",
    "P2_startup_mx_founder": "P2 · Startup MX founder",
    "P3_startup_review_founder": "P3 · Startup review founder",
    "P4_hiring_manager_verified": "P4 · Hiring manager (verified)",
    "P5_hiring_manager_mx": "P5 · Hiring manager (MX)",
    "P6_hiring_manager_review": "P6 · Hiring manager (review)",
    "P7_dept_lead_review": "P7 · Dept lead (review)",
    "P8_linkedin_lead": "P8 · LinkedIn lead",
    "P9_needs_research": "P9 · Needs research",
    "EXCLUDED_restricted": "Excluded · Restricted",
    "EXCLUDED_recruiter": "Excluded · Recruiter/HR",
    "EXCLUDED_role": "Excluded · Non-target role",
    "EXCLUDED_generic": "Excluded · Generic inbox",
    "EXCLUDED_domain": "Excluded · Non-work domain",
    "EXCLUDED_invalid": "Excluded · Invalid mailbox",
}

_TIER_BASE_SCORES = {
    "P1_startup_verified_founder": 1000.0,
    "P4_hiring_manager_verified": 900.0,
    "P2_startup_mx_founder": 800.0,
    "P5_hiring_manager_mx": 700.0,
    "P3_startup_review_founder": 600.0,
    "P6_hiring_manager_review": 500.0,
    "P7_dept_lead_review": 400.0,
    "P8_linkedin_lead": 300.0,
    "P9_needs_research": 100.0,
}

_EMAIL_STATUS_RANK = {
    "verified": 4,
    "mx_valid": 3,
    "unverified": 2,
    "unknown": 1,
    "invalid": 0,
}
_CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1, "none": 0}
_MATCH_STATUS_RANK = {
    "matched": 7,
    "verify_email": 6,
    "job_lead": 5,
    "department_lead": 4,
    "missing_contact": 3,
    "missing_headcount": 2,
    "missing_domain": 1,
    "pending": 0,
}
_RANGE_HEADCOUNT_SOURCES = frozenset({"listing_range", "site_range", "reported_range"})
_EXTRA_RESTRICTED_RE = re.compile(r"\bno\s+recruiters?\b", re.I)
_EVIDENCE_URL_RE = re.compile(r"https?://[^\s|;,'\"<>)]+")
_VALID_EMAIL_STATUSES = frozenset(_EMAIL_STATUS_RANK.keys())
_MAX_SAMPLES_DEFAULT = 5
_MAX_JOBS_BONUS = 45.0
_LIST_JOIN = " | "

PRIORITY_CSV_FIELDS = [
    "rank",
    "dedupe_key",
    "priority_tier",
    "priority_score",
    "priority_reason",
    "actionable",
    "channel",
    "domain",
    "company_name",
    "size_bucket",
    "raw_size_bucket",
    "employees_display",
    "employee_count",
    "employee_min",
    "employee_max",
    "headcount_source",
    "target_role",
    "match_status",
    "contact_name",
    "contact_title",
    "email",
    "email_kind",
    "best_email_status",
    "best_confidence",
    "linkedin_url",
    "company_linkedin_url",
    "restricted",
    "excluded_reason",
    "open_jobs_count",
    "departments",
    "sample_job_titles",
    "sample_job_urls",
    "sample_job_refs",
    "source_providers",
    "source_urls",
    "newest_published_at",
]

GAP_CSV_FIELDS = [
    "rank",
    "gap_score",
    "gap_type",
    "is_gap",
    "domain",
    "company_name",
    "department",
    "open_jobs_count",
    "unrestricted_jobs_count",
    "restricted_jobs_count",
    "size_bucket",
    "raw_size_bucket",
    "target_role",
    "employees_display",
    "employee_count",
    "employee_min",
    "employee_max",
    "headcount_source",
    "actionable_contacts_count",
    "verified_contacts_count",
    "review_contacts_count",
    "linkedin_leads_count",
    "company_linkedin_url",
    "sample_job_titles",
    "sample_job_urls",
    "newest_published_at",
]

PRIORITY_ZOHO_COLUMNS = [
    ("Priority Key", "dedupe_key"),
    ("Rank", "rank"),
    ("Tier", "priority_tier_label"),
    ("Score", "priority_score"),
    ("Reason", "priority_reason"),
    ("Channel", "channel"),
    ("Company", "company_name"),
    ("Domain", "domain"),
    ("Size", "size_bucket"),
    ("Employees", "employees_display"),
    ("Target Role", "target_role"),
    ("Match Status", "match_status"),
    ("Contact Name", "contact_name"),
    ("Contact Title", "contact_title"),
    ("Email", "email"),
    ("Email Status", "best_email_status"),
    ("Confidence", "best_confidence"),
    ("LinkedIn", "linkedin_url"),
    ("Open Jobs", "open_jobs_count"),
    ("Departments", "departments"),
    ("Sample Job Titles", "sample_job_titles"),
    ("Sample Job URL", "primary_sample_job_url"),
    ("Sources", "source_providers"),
    ("Source URL", "primary_source_url"),
    ("Restricted", "restricted_label"),
    ("Company LinkedIn", "company_linkedin_url"),
    ("Newest Job Date", "newest_published_at"),
]

_PRIORITY_CSV_SINGLE_URL_FIELDS = frozenset({"linkedin_url", "company_linkedin_url"})
_PRIORITY_CSV_MULTI_URL_FIELDS = frozenset({"sample_job_urls", "source_urls"})
_PRIORITY_ZOHO_URL_FIELDS = frozenset({
    "linkedin_url",
    "company_linkedin_url",
    "primary_sample_job_url",
    "primary_source_url",
})
_PRIORITY_ZOHO_INT_FIELDS = frozenset({"rank", "open_jobs_count"})


def _text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _norm_domain(row: dict[str, Any]) -> str:
    raw = _text(row.get("domain"))
    if not raw:
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    host = _host_without_www(raw)
    if not host or "." not in host or host.startswith(".") or ".." in host:
        return ""
    return host


def _norm_email_raw(value: Any) -> str:
    raw = _text(value)
    if not raw:
        return ""
    cleaned = _clean_email(raw)
    if cleaned:
        return cleaned
    low = raw.lower()
    return low if "@" in low and not any(ch.isspace() for ch in low) else ""


def _parse_pos_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    text = str(value).strip().replace(",", "")
    if not text or not re.fullmatch(r"[0-9]+", text):
        return None
    num = int(text)
    return num if 1 <= num <= 5_000_000 else None


def _parse_bool_false(value: Any) -> bool:
    if value is False:
        return True
    return str(value if value is not None else "").strip().lower() in {"false", "0", "no", "n"}


def _row_restricted_text(row: dict[str, Any]) -> bool:
    for key in ("restriction_note", "outreach_warning", "hiring_clue"):
        val = row.get(key)
        if not val:
            continue
        s = str(val)
        if _RESTRICTED_RE.search(s) or _EXTRA_RESTRICTED_RE.search(s):
            return True
    return False


def _row_is_restricted(row: dict[str, Any]) -> bool:
    return (
        _is_truthy(row.get("restricted"))
        or _is_truthy(row.get("outreach_restricted"))
        or _is_truthy(row.get("recipient_restricted"))
        or _row_restricted_text(row)
    )


def _extract_row_email_fields(row: dict[str, Any]) -> tuple[str, str, str]:
    """Return (chosen_email_raw, cleaned_email, email_kind) for a row."""
    direct_raw = (
        row.get("best_email")
        or row.get("primary_email")
        or row.get("email")
        or ""
    )
    review_raw = row.get("review_email") or ""
    match_status = _text(row.get("match_status")).lower()
    if _text(direct_raw):
        cleaned = _clean_email(direct_raw)
        fallback = _norm_email_raw(direct_raw)
        if match_status in {"verify_email", "job_lead", "department_lead"}:
            kind = "review"
        else:
            kind = "direct"
        return fallback, cleaned, kind
    if _text(review_raw):
        cleaned = _clean_email(review_raw)
        fallback = _norm_email_raw(review_raw)
        return fallback, cleaned, "review"
    return "", "", "none"


def _extract_contact_name(row: dict[str, Any], email_kind: str) -> str:
    if email_kind == "review":
        keys = ("review_name", "primary_name", "best_contact_name", "contact_name", "name")
    else:
        keys = ("best_contact_name", "primary_name", "contact_name", "review_name", "name")
    for key in keys:
        val = _text(row.get(key))
        if val:
            return val
    return ""


def _extract_contact_title(row: dict[str, Any], email_kind: str) -> str:
    # Never fall back to row["title"], which is the job title in v_job_outreach_contacts.
    if email_kind == "review":
        keys = ("review_title", "primary_title", "contact_title", "best_contact_title")
    else:
        keys = ("best_contact_title", "primary_title", "contact_title", "review_title")
    for key in keys:
        val = _text(row.get(key))
        if val:
            return val
    return ""


def _extract_linkedin_url(row: dict[str, Any]) -> str:
    for key in ("best_linkedin_url", "primary_linkedin_url", "linkedin_url", "contact_linkedin_url"):
        val = _clean_linkedin(row.get(key))
        if val and "/in/" in val:
            return val
    return ""


def _extract_company_linkedin_url(row: dict[str, Any]) -> str:
    val = _clean_linkedin(row.get("company_linkedin_url"))
    if val and "/company/" in val:
        return val
    return safe_http_url(row.get("company_linkedin_url"))


def _extract_job_title(row: dict[str, Any]) -> str:
    return _text(row.get("job_title") or row.get("title"))


def _extract_department(row: dict[str, Any]) -> str:
    mapped = _text(row.get("mapped_department"))
    job_title = _extract_job_title(row)
    inferred = _text(job_department({"title": job_title, "department": ""})) if job_title else ""
    if mapped and mapped.lower() not in {"other", "unspecified", "general", "technical", "engineering"}:
        return mapped
    if inferred:
        return inferred
    if mapped:
        return mapped
    dept = _text(row.get("department"))
    if dept:
        return dept
    return "Unspecified"


def _extract_listing_key(row: dict[str, Any], domain: str, job_title: str) -> str:
    source_table = _text(row.get("source_table"))
    job_id = _text(row.get("job_id"))
    if source_table and job_id:
        return f"{source_table}/{job_id}"
    listing_key = row.get("listing_key")
    if isinstance(listing_key, (tuple, list)) and len(listing_key) == 2:
        st, jid = _text(listing_key[0]), _text(listing_key[1])
        if st and jid:
            return f"{st}/{jid}"
    job_key = _text(row.get("job_key"))
    if job_key:
        parts = job_key.split("/")
        if len(parts) >= 3 and parts[-1].isdecimal():
            return "/".join(parts[:-1])
        return job_key
    job_url = safe_http_url(row.get("job_url"))
    if job_url:
        return f"url:{job_url}"
    return f"fallback:{domain}|{job_title.lower()}"


def _extract_job_ref(row: dict[str, Any]) -> str:
    source_table = _text(row.get("source_table"))
    job_id = _text(row.get("job_id"))
    if source_table and job_id:
        return f"{source_table}/{job_id}"
    job_key = _text(row.get("job_key"))
    if job_key:
        parts = job_key.split("/")
        if len(parts) >= 3 and parts[-1].isdecimal():
            return "/".join(parts[:-1])
        return job_key
    return ""


def _extract_source_urls(row: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for key in ("source_url", "evidence_url"):
        cleaned = safe_http_url(row.get(key))
        if cleaned:
            urls.append(cleaned)
    raw_list = row.get("source_urls")
    if isinstance(raw_list, (list, tuple, set)):
        for item in raw_list:
            cleaned = safe_http_url(item)
            if cleaned:
                urls.append(cleaned)
    elif isinstance(raw_list, str) and raw_list.strip():
        for part in re.split(r"[\s|;,]+", raw_list.strip()):
            cleaned = safe_http_url(part)
            if cleaned:
                urls.append(cleaned)
    evidence = _text(row.get("match_evidence") or row.get("evidence"))
    if evidence:
        for match in _EVIDENCE_URL_RE.findall(evidence):
            cleaned = safe_http_url(match.rstrip(".,;:)"))
            if cleaned:
                urls.append(cleaned)
    return list(dict.fromkeys(urls))


def _normalize_size_info(row: dict[str, Any]) -> tuple[str, str, str, int | None, int | None, int | None, str]:
    """Return (size_bucket, raw_size_bucket, target_role, emp_count, emp_min, emp_max, headcount_source).

    Never invents midpoints from ranges; conflicting ranges crossing 30 stay ``unknown``.
    """
    hc_source = _text(row.get("headcount_source")).lower()
    emp_count = _parse_pos_int(row.get("employee_count"))
    emp_min = _parse_pos_int(row.get("employee_min"))
    emp_max = _parse_pos_int(row.get("employee_max"))

    # Also inspect nested discovery bounds if present.
    discovery = row.get("discovery") if isinstance(row.get("discovery"), dict) else {}
    if emp_min is None:
        emp_min = _parse_pos_int(discovery.get("employee_min"))
    if emp_max is None:
        emp_max = _parse_pos_int(discovery.get("employee_max"))

    if hc_source == "conflict":
        return "unknown", "unknown", "unknown", None, emp_min, emp_max, "conflict"

    if emp_count is not None:
        raw_bucket, role, _ = classify_size(emp_count)
        bucket = "<30" if role == "founder" else ("30+" if role == "hiring_manager" else "unknown")
        return bucket, raw_bucket, role, emp_count, None, None, hc_source

    if emp_min is not None and emp_max is not None:
        if hc_source in _RANGE_HEADCOUNT_SOURCES:
            probe = {
                "employee_count": None,
                "headcount_source": hc_source,
                "employee_min": emp_min,
                "employee_max": emp_max,
                "manual_override": _is_truthy(row.get("manual_override")),
            }
            raw_bucket, role, _ = company_size(probe)
            bucket = "<30" if role == "founder" else ("30+" if role == "hiring_manager" else "unknown")
            return bucket, raw_bucket, role, None, emp_min, emp_max, hc_source
        # Range supplied without an approved headcount_source stays unknown (matches SQL view).
        return "unknown", "unknown", "unknown", None, emp_min, emp_max, hc_source

    explicit_bucket = _text(row.get("size_bucket")).lower()
    if explicit_bucket in {"<30", "startup_lt30"}:
        return "<30", "startup_lt30", "founder", None, None, None, hc_source
    if explicit_bucket == "mid_30_300":
        return "30+", "mid_30_300", "hiring_manager", None, None, None, hc_source
    if explicit_bucket == "enterprise_gt300":
        return "30+", "enterprise_gt300", "hiring_manager", None, None, None, hc_source
    if explicit_bucket == "30+":
        return "30+", "30+", "hiring_manager", None, None, None, hc_source

    return "unknown", "unknown", "unknown", None, None, None, hc_source


def _format_employees_display(
    emp_count: int | None,
    emp_min: int | None,
    emp_max: int | None,
    size_bucket: str,
) -> str:
    if emp_count is not None:
        return str(emp_count)
    if emp_min is not None and emp_max is not None and emp_min <= emp_max:
        if emp_max == 5_000_000:
            return f"{emp_min}+"
        if emp_min == emp_max:
            return str(emp_min)
        return f"{emp_min}-{emp_max}"
    if size_bucket in {"<30", "30+"}:
        return size_bucket
    return ""


def _norm_email_status(raw: Any) -> str:
    val = _text(raw).lower()
    if val in {"valid", "verified"}:
        return "verified"
    if val in {"invalid", "bounced", "undeliverable"}:
        return "invalid"
    if val in {"accept_all", "accept-all", "catch_all", "catch-all", "risky", "disposable", "unverified"}:
        return "unverified"
    if val == "mx_valid":
        return "mx_valid"
    return "unknown"


def _norm_confidence(raw: Any) -> str:
    val = _text(raw).lower()
    return val if val in _CONFIDENCE_RANK else "none"


def _norm_match_status(raw: Any) -> str:
    val = _text(raw).lower()
    return val if val in _MATCH_STATUS_RANK else "pending"


def _norm_provider(row: dict[str, Any]) -> str:
    val = _text(row.get("best_email_source") or row.get("source_provider") or row.get("provider"))
    return "" if val.lower() == "none" else val


def _norm_published_date(raw: Any) -> str:
    val = _text(raw)
    if not val:
        return ""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", val)
    return m.group(1) if m else val[:10]


def _row_email_status(row: dict[str, Any]) -> str:
    return _norm_email_status(
        row.get("email_status") or row.get("primary_email_verified") or row.get("best_email_status")
    )


def _is_target_linkedin_role(contact_title: str, size_bucket: str, department: str = "") -> bool:
    if not contact_title:
        return False
    cat = role_category(contact_title)
    if size_bucket == "<30":
        return cat == "founder"
    if size_bucket == "30+":
        if cat == "hiring_manager":
            return True
        dept = _text(department)
        if dept and dept.lower() not in {"unspecified", "other", "unknown"}:
            return department_match(contact_title, [dept])
        return cat in {"dept_head", "exec"}
    return False


def _is_recruiter_or_hr(contact_title: str, role_kind: str = "") -> bool:
    rk = _text(role_kind).lower()
    if rk in {"recruiter", "hr"}:
        return True
    return role_category(contact_title) in {"recruiter", "hr"}


def _collect_global_flags(
    rows: list[dict[str, Any]],
) -> tuple[set[str], set[tuple[str, str]], set[str], set[str], set[str]]:
    """Pre-scan all rows for sticky restricted, invalid, recruiter/HR, and size-conflict signals."""
    restricted_emails: set[str] = set()
    restricted_names: set[tuple[str, str]] = set()
    invalid_emails: set[str] = set()
    recruiter_emails: set[str] = set()
    domain_buckets: dict[str, set[str]] = defaultdict(set)

    conflict_domains: set[str] = set()
    for row in rows:
        domain = _norm_domain(row)
        email_raw, email_clean, email_kind = _extract_row_email_fields(row)
        email_key = email_clean or email_raw
        contact_name = _extract_contact_name(row, email_kind)
        contact_title = _extract_contact_title(row, email_kind)
        role_kind = _text(row.get("role_kind")).lower()

        if domain:
            hc_source = _text(row.get("headcount_source")).lower()
            if hc_source == "conflict":
                conflict_domains.add(domain)
            else:
                sb = _normalize_size_info(row)[0]
                if sb in {"<30", "30+"}:
                    domain_buckets[domain].add(sb)

        if _row_is_restricted(row):
            for key in ("best_email", "primary_email", "review_email", "contact_email", "email"):
                em = _norm_email_raw(row.get(key))
                if em:
                    restricted_emails.add(em)
            raw_emails = row.get("emails")
            if isinstance(raw_emails, (list, tuple, set)):
                for item in raw_emails:
                    em = _norm_email_raw(item)
                    if em:
                        restricted_emails.add(em)
            if contact_name and domain:
                restricted_names.add((contact_name.lower(), domain))

        if email_key:
            status = _row_email_status(row)
            email_host = email_key.partition("@")[2]
            if status == "invalid" or (_parse_bool_false(row.get("mx_valid")) and domain and email_host == domain):
                invalid_emails.add(email_key)
            if _is_recruiter_or_hr(contact_title, role_kind):
                recruiter_emails.add(email_key)

    conflict_domains.update(dom for dom, seen in domain_buckets.items() if len(seen) > 1)
    return restricted_emails, restricted_names, invalid_emails, recruiter_emails, conflict_domains


def _merge_size_state(
    state: dict[str, Any],
    size_bucket: str,
    raw_size_bucket: str,
    target_role: str,
    emp_count: int | None,
    emp_min: int | None,
    emp_max: int | None,
    hc_source: str,
) -> None:
    if hc_source == "conflict":
        state["size_bucket"] = "unknown"
        state["raw_size_bucket"] = "unknown"
        state["target_role"] = "unknown"
        state["employee_count"] = None
        state["employee_min"] = emp_min
        state["employee_max"] = emp_max
        state["headcount_source"] = "conflict"
        state["headcount_conflict"] = True
        return

    if size_bucket == "unknown":
        # Preserve range metadata for transparency without downgrading a valid count
        # unless no size info exists yet.
        if state["size_bucket"] == "unknown":
            if state["employee_min"] is None and emp_min is not None:
                state["employee_min"] = emp_min
            if state["employee_max"] is None and emp_max is not None:
                state["employee_max"] = emp_max
            if not state["headcount_source"] and hc_source:
                state["headcount_source"] = hc_source
        return

    if state["headcount_conflict"]:
        return

    if state["size_bucket"] == "unknown":
        state["size_bucket"] = size_bucket
        state["raw_size_bucket"] = raw_size_bucket
        state["target_role"] = target_role
        state["employee_count"] = emp_count
        state["employee_min"] = emp_min
        state["employee_max"] = emp_max
        state["headcount_source"] = hc_source
        return

    if state["size_bucket"] != size_bucket:
        # Conflicting <30 vs 30+ signals must stay unknown rather than guessing.
        state["size_bucket"] = "unknown"
        state["raw_size_bucket"] = "unknown"
        state["target_role"] = "unknown"
        state["employee_count"] = None
        state["employee_min"] = None
        state["employee_max"] = None
        state["headcount_source"] = "conflict"
        state["headcount_conflict"] = True
        return

    if state["employee_count"] is None and emp_count is not None:
        state["employee_count"] = emp_count
        state["employee_min"] = None
        state["employee_max"] = None
        state["headcount_source"] = hc_source or state["headcount_source"]
    elif state["employee_min"] is None and emp_min is not None and state["employee_count"] is None:
        state["employee_min"] = emp_min
        state["employee_max"] = emp_max
        state["headcount_source"] = hc_source or state["headcount_source"]


def _best_title(current: str, candidate: str) -> str:
    if not candidate:
        return current
    if not current:
        return candidate

    def _title_rank(t: str) -> tuple[int, int]:
        cat = role_category(t)
        cat_score = {
            "recruiter": 7,
            "hr": 7,
            "founder": 6,
            "hiring_manager": 5,
            "dept_head": 4,
            "exec": 3,
            "other": 1,
        }.get(cat, 0)
        generic = 0 if t.lower() in {"job contact", "company inbox"} else 1
        return (cat_score, generic)

    return candidate if _title_rank(candidate) > _title_rank(current) else current


def _score_person(entry: dict[str, Any]) -> tuple[str, float, bool, str, str]:
    """Return (priority_tier, priority_score, actionable, excluded_reason, priority_reason)."""
    email = entry["email"]
    domain = entry["domain"]
    title = entry["contact_title"]
    role_kind = entry["role_kind"]
    size_bucket = entry["size_bucket"]
    target_role = entry["target_role"]
    match_status = entry["match_status"]
    email_status = entry["best_email_status"]
    confidence = entry["best_confidence"]
    linkedin_url = entry["linkedin_url"]
    open_jobs = entry["open_jobs_count"]
    departments = entry["departments"]

    if entry["restricted"]:
        return "EXCLUDED_restricted", 0.0, False, "restricted", "excluded: restricted listing/recipient"
    if entry["recruiter_flag"] or _is_recruiter_or_hr(title, role_kind):
        return "EXCLUDED_recruiter", 0.0, False, "recruiter_or_hr", "excluded: recruiter/HR contact"
    if title and _EXCLUDED_ROLE_RE.search(title):
        return "EXCLUDED_role", 0.0, False, "excluded_role", "excluded: non-target/former/investor role"

    if email:
        if is_boilerplate_email(email) or is_generic_email(email):
            return "EXCLUDED_generic", 0.0, False, "generic_or_boilerplate_email", "excluded: generic/boilerplate inbox"
        if not domain or not work_email(email, domain):
            return "EXCLUDED_domain", 0.0, False, "non_work_email", "excluded: non-work or mismatched domain email"
        if entry["invalid_flag"] or email_status == "invalid":
            return "EXCLUDED_invalid", 0.0, False, "invalid_email", "excluded: invalid/bounced mailbox"

    cat = role_category(title) if title else ""
    tier = "P9_needs_research"
    actionable = False
    startup_li_boost = 0.0

    if email and domain and size_bucket == "<30" and target_role == "founder":
        founder_ok = (cat == "founder") if title else (match_status in {"matched", "verify_email"})
        if founder_ok:
            if match_status == "matched" and email_status == "verified":
                tier, actionable = "P1_startup_verified_founder", True
            elif match_status == "matched" and email_status == "mx_valid":
                tier, actionable = "P2_startup_mx_founder", True
            elif match_status in {"matched", "verify_email", "job_lead", "department_lead"} or email_status == "unverified":
                tier, actionable = "P3_startup_review_founder", True
    elif email and domain and size_bucket == "30+" and target_role == "hiring_manager":
        if match_status == "matched" and email_status == "verified":
            tier, actionable = "P4_hiring_manager_verified", True
        elif match_status == "matched" and email_status == "mx_valid":
            tier, actionable = "P5_hiring_manager_mx", True
        elif match_status in {"matched", "verify_email", "job_lead"}:
            tier, actionable = "P6_hiring_manager_review", True
        elif match_status == "department_lead":
            tier, actionable = "P7_dept_lead_review", True
    elif (
        not email
        and domain
        and linkedin_url
        and entry["contact_name"]
        and (
            _is_target_linkedin_role(title, size_bucket, departments[0] if len(departments) == 1 else "")
            if len(departments) == 1
            else any(_is_target_linkedin_role(title, size_bucket, d) for d in (departments or [""]))
        )
    ):
        tier, actionable = "P8_linkedin_lead", True
        startup_li_boost = 20.0 if size_bucket == "<30" else 0.0

    base = _TIER_BASE_SCORES[tier]
    jobs_bonus = round(min(_MAX_JOBS_BONUS, 10.0 * math.log1p(max(0, open_jobs))), 2)
    email_bonus = {"verified": 10.0, "mx_valid": 5.0, "unverified": 1.0}.get(email_status, 0.0) if email else 0.0
    conf_bonus = {"high": 6.0, "medium": 3.0, "low": 1.0}.get(confidence, 0.0)
    profile_bonus = (
        (4.0 if linkedin_url else 0.0)
        + (3.0 if entry["contact_name"] else 0.0)
        + (2.0 if title else 0.0)
    )
    dept_bonus = 2.0 if len(departments) >= 2 else 0.0

    # Max bonus inside any tier: 45 + 10 + 6 + 9 + 2 (+20 startup LI within P8) <= 92 < 100.
    # Lower tiers can never overtake higher tiers.
    total = round(base + startup_li_boost + jobs_bonus + email_bonus + conf_bonus + profile_bonus + dept_bonus, 2)
    parts = [f"{tier} ({int(base)})"]
    if startup_li_boost:
        parts.append(f"startup={int(startup_li_boost)}")
    parts.append(f"jobs={jobs_bonus:.2f} ({open_jobs})")
    if email_bonus:
        parts.append(f"email={int(email_bonus)}")
    if conf_bonus:
        parts.append(f"conf={int(conf_bonus)}")
    if profile_bonus:
        parts.append(f"profile={int(profile_bonus)}")
    if dept_bonus:
        parts.append(f"multi_dept={int(dept_bonus)}")
    return tier, total, actionable, "", " + ".join(parts)


def rollup_people(rows: Iterable[dict[str, Any]], *, max_samples: int = _MAX_SAMPLES_DEFAULT) -> list[dict[str, Any]]:
    """Deduplicate job-contact rows to one ranked dict per person (including excluded rows)."""
    raw_rows = list(rows or [])
    cap = max(1, int(max_samples))
    restricted_emails, restricted_names, invalid_emails, recruiter_emails, conflict_domains = (
        _collect_global_flags(raw_rows)
    )

    groups: dict[str, dict[str, Any]] = {}

    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        domain = _norm_domain(row)
        company_name = _text(row.get("company_name")) or domain or "Unknown company"
        email_raw, email_clean, email_kind = _extract_row_email_fields(row)
        email = email_clean or email_raw
        contact_name = _extract_contact_name(row, email_kind)
        contact_title = _extract_contact_title(row, email_kind)
        role_kind = _text(row.get("role_kind")).lower()
        linkedin_url = _extract_linkedin_url(row)
        company_linkedin_url = _extract_company_linkedin_url(row)

        if email:
            dedupe_key = f"email:{email}|{domain}"
            channel = "email"
        elif contact_name:
            owner = domain or company_name.lower()
            dedupe_key = f"name:{contact_name.lower()}|{owner}"
            channel = "linkedin" if linkedin_url else "none"
        elif linkedin_url:
            dedupe_key = f"linkedin:{linkedin_url.lower()}|{domain}"
            channel = "linkedin"
        else:
            continue

        state = groups.get(dedupe_key)
        if state is None:
            state = {
                "dedupe_key": dedupe_key,
                "domain": domain,
                "company_name": company_name,
                "contact_name": contact_name,
                "contact_title": contact_title,
                "role_kind": role_kind,
                "email": email,
                "email_kind": email_kind if email else ("linkedin_only" if linkedin_url else "none"),
                "channel": channel,
                "linkedin_url": linkedin_url,
                "company_linkedin_url": company_linkedin_url,
                "restricted": False,
                "invalid_flag": False,
                "recruiter_flag": False,
                "best_email_status": "unknown",
                "best_confidence": "none",
                "match_status": "pending",
                "size_bucket": "unknown",
                "raw_size_bucket": "unknown",
                "target_role": "unknown",
                "employee_count": None,
                "employee_min": None,
                "employee_max": None,
                "headcount_source": "",
                "headcount_conflict": False,
                "departments_map": {},
                "listings": {},
                "source_providers": set(),
                "source_urls": set(),
                "newest_published_at": "",
            }
            groups[dedupe_key] = state
        else:
            if (not state["company_name"] or state["company_name"] == state["domain"]) and company_name:
                state["company_name"] = company_name
            if not state["contact_name"] and contact_name:
                state["contact_name"] = contact_name
            state["contact_title"] = _best_title(state["contact_title"], contact_title)
            if not state["role_kind"] and role_kind:
                state["role_kind"] = role_kind
            if email_kind == "direct" and state["email_kind"] == "review":
                state["email_kind"] = "direct"
            if not state["linkedin_url"] and linkedin_url:
                state["linkedin_url"] = linkedin_url
            if not state["company_linkedin_url"] and company_linkedin_url:
                state["company_linkedin_url"] = company_linkedin_url

        if _row_is_restricted(row) or (email and email in restricted_emails) or (
            contact_name and domain and (contact_name.lower(), domain) in restricted_names
        ):
            state["restricted"] = True
        if email and email in invalid_emails:
            state["invalid_flag"] = True
        if (email and email in recruiter_emails) or _is_recruiter_or_hr(contact_title, role_kind):
            state["recruiter_flag"] = True

        status = _row_email_status(row)
        if email and status != "unknown":
            if status == "invalid":
                state["invalid_flag"] = True
            elif _EMAIL_STATUS_RANK[status] > _EMAIL_STATUS_RANK[state["best_email_status"]]:
                state["best_email_status"] = status

        conf = _norm_confidence(row.get("confidence"))
        if _CONFIDENCE_RANK[conf] > _CONFIDENCE_RANK[state["best_confidence"]]:
            state["best_confidence"] = conf

        mstatus = _norm_match_status(row.get("match_status"))
        if _MATCH_STATUS_RANK[mstatus] > _MATCH_STATUS_RANK[state["match_status"]]:
            state["match_status"] = mstatus

        if domain and domain in conflict_domains:
            state["size_bucket"] = "unknown"
            state["raw_size_bucket"] = "unknown"
            state["target_role"] = "unknown"
            state["employee_count"] = None
            state["employee_min"] = None
            state["employee_max"] = None
            state["headcount_source"] = "conflict"
            state["headcount_conflict"] = True
        else:
            _merge_size_state(state, *_normalize_size_info(row))

        dept = _extract_department(row)
        if dept:
            state["departments_map"].setdefault(dept.lower(), dept)

        job_title = _extract_job_title(row)
        job_url = safe_http_url(row.get("job_url"))
        job_ref = _extract_job_ref(row)
        pub_date = _norm_published_date(row.get("published_at"))
        if pub_date > state["newest_published_at"]:
            state["newest_published_at"] = pub_date

        lkey = _extract_listing_key(row, domain, job_title)
        prev_listing = state["listings"].get(lkey)
        if prev_listing is None or pub_date > prev_listing[0]:
            state["listings"][lkey] = (pub_date, job_title, job_url, job_ref)

        provider = _norm_provider(row)
        if provider:
            state["source_providers"].add(provider)
        for src_url in _extract_source_urls(row):
            state["source_urls"].add(src_url)

    # Merge LinkedIn-only name+domain entries into a unique matching email+domain entry (NFKD-folded).
    email_keys_by_name_domain: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key, state in groups.items():
        if key.startswith("email:") and state["contact_name"] and state["domain"]:
            email_keys_by_name_domain[(_canonical_name(state["contact_name"]), state["domain"])].append(key)
    for key in list(groups):
        if not key.startswith("name:"):
            continue
        state = groups[key]
        if not state["contact_name"] or not state["domain"]:
            continue
        matches = email_keys_by_name_domain.get((_canonical_name(state["contact_name"]), state["domain"]), [])
        if len(matches) != 1:
            continue
        target = groups[matches[0]]
        target["contact_title"] = _best_title(target["contact_title"], state["contact_title"])
        if not target["role_kind"] and state["role_kind"]:
            target["role_kind"] = state["role_kind"]
        if not target["linkedin_url"] and state["linkedin_url"]:
            target["linkedin_url"] = state["linkedin_url"]
        if not target["company_linkedin_url"] and state["company_linkedin_url"]:
            target["company_linkedin_url"] = state["company_linkedin_url"]
        target["restricted"] |= state["restricted"]
        target["recruiter_flag"] |= state["recruiter_flag"]
        if _CONFIDENCE_RANK[state["best_confidence"]] > _CONFIDENCE_RANK[target["best_confidence"]]:
            target["best_confidence"] = state["best_confidence"]
        if _MATCH_STATUS_RANK[state["match_status"]] > _MATCH_STATUS_RANK[target["match_status"]]:
            target["match_status"] = state["match_status"]
        if state["headcount_conflict"]:
            _merge_size_state(
                target, "unknown", "unknown", "unknown", None,
                state["employee_min"], state["employee_max"], "conflict",
            )
        else:
            _merge_size_state(
                target, state["size_bucket"], state["raw_size_bucket"], state["target_role"],
                state["employee_count"], state["employee_min"], state["employee_max"],
                state["headcount_source"],
            )
        for dept_k, dept_v in state["departments_map"].items():
            target["departments_map"].setdefault(dept_k, dept_v)
        for lkey, lval in state["listings"].items():
            prev_listing = target["listings"].get(lkey)
            if prev_listing is None or lval[0] > prev_listing[0]:
                target["listings"][lkey] = lval
        target["source_providers"].update(state["source_providers"])
        target["source_urls"].update(state["source_urls"])
        if state["newest_published_at"] > target["newest_published_at"]:
            target["newest_published_at"] = state["newest_published_at"]
        del groups[key]

    results: list[dict[str, Any]] = []
    for state in groups.values():
        if state["invalid_flag"]:
            state["best_email_status"] = "invalid"

        sorted_listings = sorted(
            state["listings"].values(),
            key=lambda item: (item[0], item[1].lower(), item[3]),
            reverse=True,
        )
        sample_titles: list[str] = []
        seen_titles: set[str] = set()
        sample_urls: list[str] = []
        seen_urls: set[str] = set()
        sample_refs: list[str] = []
        seen_refs: set[str] = set()
        for _, jt, ju, jr in sorted_listings:
            if jt and jt.lower() not in seen_titles and len(sample_titles) < cap:
                seen_titles.add(jt.lower())
                sample_titles.append(jt)
            if ju and ju not in seen_urls and len(sample_urls) < cap:
                seen_urls.add(ju)
                sample_urls.append(ju)
            if jr and jr not in seen_refs and len(sample_refs) < cap:
                seen_refs.add(jr)
                sample_refs.append(jr)

        departments = sorted(state["departments_map"].values(), key=lambda d: d.lower())
        entry: dict[str, Any] = {
            "dedupe_key": state["dedupe_key"],
            "domain": state["domain"],
            "company_name": state["company_name"],
            "contact_name": state["contact_name"],
            "contact_title": state["contact_title"],
            "role_kind": state["role_kind"],
            "email": state["email"],
            "email_kind": state["email_kind"],
            "channel": state["channel"],
            "linkedin_url": state["linkedin_url"],
            "company_linkedin_url": state["company_linkedin_url"],
            "open_jobs_count": len(state["listings"]),
            "departments": departments,
            "sample_job_titles": sample_titles,
            "sample_job_urls": sample_urls,
            "sample_job_refs": sample_refs,
            "restricted": state["restricted"],
            "invalid_flag": state["invalid_flag"],
            "recruiter_flag": state["recruiter_flag"],
            "best_email_status": state["best_email_status"],
            "best_confidence": state["best_confidence"],
            "match_status": state["match_status"],
            "source_urls": sorted(state["source_urls"]),
            "source_providers": sorted(state["source_providers"]),
            "size_bucket": state["size_bucket"],
            "raw_size_bucket": state["raw_size_bucket"],
            "target_role": state["target_role"],
            "employee_count": state["employee_count"],
            "employee_min": state["employee_min"],
            "employee_max": state["employee_max"],
            "headcount_source": state["headcount_source"],
            "employees_display": _format_employees_display(
                state["employee_count"],
                state["employee_min"],
                state["employee_max"],
                state["size_bucket"],
            ),
            "newest_published_at": state["newest_published_at"],
        }
        tier, score, actionable, excluded_reason, reason = _score_person(entry)
        entry["priority_tier"] = tier
        entry["priority_tier_label"] = TIER_LABELS[tier]
        entry["priority_score"] = score
        entry["actionable"] = actionable
        entry["excluded_reason"] = excluded_reason
        entry["priority_reason"] = reason
        results.append(entry)

    results.sort(
        key=lambda r: (
            not r["actionable"],
            -r["priority_score"],
            "" if not r["newest_published_at"] else "0",
            -int(re.sub(r"\D", "", r["newest_published_at"])[:8] or "0"),
            -r["open_jobs_count"],
            r["domain"],
            r["contact_name"].lower(),
            r["email"],
            r["dedupe_key"],
        )
    )
    for idx, entry in enumerate(results, start=1):
        entry["rank"] = idx
    return results


def build_priority_queue(
    rows: Iterable[dict[str, Any]],
    *,
    max_samples: int = _MAX_SAMPLES_DEFAULT,
    include_excluded: bool = False,
) -> list[dict[str, Any]]:
    """Build the ranked person-level outreach queue.

    Excludes restricted, recruiter/HR, generic, non-work, and invalid rows by default.
    """
    rolled = rollup_people(rows, max_samples=max_samples)
    if include_excluded:
        return rolled
    kept = [r for r in rolled if r["actionable"] and not r["restricted"]]
    for idx, entry in enumerate(kept, start=1):
        entry["rank"] = idx
    return kept


def build_company_dept_gaps(
    rows: Iterable[dict[str, Any]],
    *,
    max_samples: int = _MAX_SAMPLES_DEFAULT,
    only_gaps: bool = True,
) -> list[dict[str, Any]]:
    """Rank ``(domain, department)`` opportunities with zero actionable contacts."""
    raw_rows = list(rows or [])
    cap = max(1, int(max_samples))
    restricted_emails, restricted_names, invalid_emails, recruiter_emails, conflict_domains = (
        _collect_global_flags(raw_rows)
    )

    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        domain = _norm_domain(row)
        company_name = _text(row.get("company_name")) or domain or "Unknown company"
        department = _extract_department(row)
        key = (domain, "" if domain else company_name.lower(), department.lower())
        state = buckets.get(key)
        if state is None:
            state = {
                "domain": domain,
                "company_name": company_name,
                "department": department,
                "size_bucket": "unknown",
                "raw_size_bucket": "unknown",
                "target_role": "unknown",
                "employee_count": None,
                "employee_min": None,
                "employee_max": None,
                "headcount_source": "",
                "headcount_conflict": False,
                "company_linkedin_url": "",
                "listings": {},
                "restricted_listings": set(),
                "actionable_emails": set(),
                "verified_emails": set(),
                "review_emails": set(),
                "linkedin_candidates": [],
                "newest_published_at": "",
            }
            buckets[key] = state
        else:
            if (not state["company_name"] or state["company_name"] == state["domain"]) and company_name:
                state["company_name"] = company_name

        company_li = _extract_company_linkedin_url(row)
        if not state["company_linkedin_url"] and company_li:
            state["company_linkedin_url"] = company_li

        if domain and domain in conflict_domains:
            state["size_bucket"] = "unknown"
            state["raw_size_bucket"] = "unknown"
            state["target_role"] = "unknown"
            state["employee_count"] = None
            state["employee_min"] = None
            state["employee_max"] = None
            state["headcount_source"] = "conflict"
            state["headcount_conflict"] = True
        else:
            _merge_size_state(state, *_normalize_size_info(row))

        job_title = _extract_job_title(row)
        job_url = safe_http_url(row.get("job_url"))
        pub_date = _norm_published_date(row.get("published_at"))
        if pub_date > state["newest_published_at"]:
            state["newest_published_at"] = pub_date

        lkey = _extract_listing_key(row, domain, job_title)
        prev = state["listings"].get(lkey)
        if prev is None or pub_date > prev[0]:
            state["listings"][lkey] = (pub_date, job_title, job_url)

        row_restricted = _row_is_restricted(row)
        if row_restricted:
            state["restricted_listings"].add(lkey)

        email_raw, email_clean, email_kind = _extract_row_email_fields(row)
        email = email_clean or email_raw
        contact_name = _extract_contact_name(row, email_kind)
        contact_title = _extract_contact_title(row, email_kind)
        role_kind = _text(row.get("role_kind")).lower()
        linkedin_url = _extract_linkedin_url(row)
        status = _row_email_status(row)
        match_status = _norm_match_status(row.get("match_status"))

        is_blocked_person = (
            row_restricted
            or _is_recruiter_or_hr(contact_title, role_kind)
            or bool(contact_title and _EXCLUDED_ROLE_RE.search(contact_title))
            or (email and email in restricted_emails)
            or (email and email in recruiter_emails)
            or (email and email in invalid_emails)
            or (not email and contact_name and domain and (contact_name.lower(), domain) in restricted_names)
        )
        if is_blocked_person:
            continue

        if email and domain and work_email(email, domain) and not is_boilerplate_email(email) and not is_generic_email(email):
            if status != "invalid" and match_status in {"matched", "verify_email", "job_lead", "department_lead"}:
                if match_status == "department_lead" and scope_match(contact_title, row.get("location")) is None:
                    continue
                state["actionable_emails"].add(email)
                if match_status == "matched" and status == "verified":
                    state["verified_emails"].add(email)
                elif email_kind == "review" or status == "unverified" or match_status != "matched":
                    state["review_emails"].add(email)
        elif not email and domain and linkedin_url and contact_name:
            if scope_match(contact_title, row.get("location")) is not None:
                state["linkedin_candidates"].append((linkedin_url.lower(), contact_title))

    out: list[dict[str, Any]] = []
    for state in buckets.values():
        open_jobs = len(state["listings"])
        restricted_jobs = len(state["restricted_listings"])
        unrestricted_jobs = max(0, open_jobs - restricted_jobs)
        actionable_cnt = len(state["actionable_emails"])
        verified_cnt = len(state["verified_emails"])
        review_cnt = len(state["review_emails"])
        linkedin_leads = {
            url for url, title in state["linkedin_candidates"]
            if _is_target_linkedin_role(title, state["size_bucket"], state["department"])
        }
        linkedin_cnt = len(linkedin_leads)
        has_conflict = state["headcount_conflict"]
        is_gap = has_conflict or (actionable_cnt == 0 and linkedin_cnt == 0)

        if only_gaps and not is_gap:
            continue

        if not state["domain"]:
            gap_type = "no_domain"
        elif has_conflict:
            gap_type = "headcount_conflict"
        elif is_gap and unrestricted_jobs == 0:
            gap_type = "all_restricted"
        elif is_gap and state["size_bucket"] != "unknown":
            gap_type = "no_contact_known_headcount"
        elif is_gap:
            gap_type = "no_contact_unknown_headcount"
        elif actionable_cnt == 0 and linkedin_cnt > 0:
            gap_type = "linkedin_only"
        elif verified_cnt == 0 and review_cnt > 0:
            gap_type = "review_only"
        else:
            gap_type = "covered"

        if is_gap and unrestricted_jobs > 0:
            size_boost = 25 if state["size_bucket"] == "<30" else (20 if state["size_bucket"] == "30+" else 10)
            if not state["domain"]:
                size_boost = 0
            gap_score = unrestricted_jobs * 10 + size_boost
        else:
            gap_score = 0

        sorted_listings = sorted(
            state["listings"].values(),
            key=lambda item: (item[0], item[1].lower()),
            reverse=True,
        )
        sample_titles: list[str] = []
        seen_t: set[str] = set()
        sample_urls: list[str] = []
        seen_u: set[str] = set()
        for _, jt, ju in sorted_listings:
            if jt and jt.lower() not in seen_t and len(sample_titles) < cap:
                seen_t.add(jt.lower())
                sample_titles.append(jt)
            if ju and ju not in seen_u and len(sample_urls) < cap:
                seen_u.add(ju)
                sample_urls.append(ju)

        out.append({
            "gap_score": gap_score,
            "gap_type": gap_type,
            "is_gap": is_gap,
            "domain": state["domain"],
            "company_name": state["company_name"],
            "department": state["department"],
            "open_jobs_count": open_jobs,
            "unrestricted_jobs_count": unrestricted_jobs,
            "restricted_jobs_count": restricted_jobs,
            "size_bucket": state["size_bucket"],
            "raw_size_bucket": state["raw_size_bucket"],
            "target_role": state["target_role"],
            "employee_count": state["employee_count"],
            "employee_min": state["employee_min"],
            "employee_max": state["employee_max"],
            "headcount_source": state["headcount_source"],
            "employees_display": _format_employees_display(
                state["employee_count"],
                state["employee_min"],
                state["employee_max"],
                state["size_bucket"],
            ),
            "actionable_contacts_count": actionable_cnt,
            "verified_contacts_count": verified_cnt,
            "review_contacts_count": review_cnt,
            "linkedin_leads_count": linkedin_cnt,
            "company_linkedin_url": state["company_linkedin_url"],
            "sample_job_titles": sample_titles,
            "sample_job_urls": sample_urls,
            "newest_published_at": state["newest_published_at"],
        })

    out.sort(
        key=lambda r: (
            not r["is_gap"],
            -r["gap_score"],
            -int(re.sub(r"\D", "", r["newest_published_at"])[:8] or "0"),
            -r["open_jobs_count"],
            r["domain"],
            r["company_name"].lower(),
            r["department"].lower(),
        )
    )
    for idx, item in enumerate(out, start=1):
        item["rank"] = idx
    return out


def _filter_exportable(rows: Iterable[dict[str, Any]], *, include_excluded: bool) -> list[dict[str, Any]]:
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if not include_excluded:
            tier = str(row.get("priority_tier") or "")
            if row.get("actionable") is False or _is_truthy(row.get("restricted")) or tier.startswith("EXCLUDED_"):
                continue
        out.append(row)
    return out


def _join_list(value: Any, *, is_urls: bool = False) -> str:
    if isinstance(value, (list, tuple)):
        items = [safe_http_url(v) if is_urls else _text(v) for v in value]
        return _LIST_JOIN.join(item for item in items if item)
    if value is None:
        return ""
    return safe_http_url(value) if is_urls else _text(value)


def write_priority_csv(
    rows: Iterable[dict[str, Any]],
    path: str | Path,
    *,
    include_excluded: bool = False,
) -> int:
    """Write CSV-formula-safe prioritized contacts CSV; excludes restricted/recruiter rows by default."""
    export_rows = _filter_exportable(rows, include_excluded=include_excluded)
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=PRIORITY_CSV_FIELDS)
        writer.writeheader()
        for row in export_rows:
            out: dict[str, Any] = {}
            for key in PRIORITY_CSV_FIELDS:
                val = row.get(key)
                if key in _PRIORITY_CSV_SINGLE_URL_FIELDS:
                    val = safe_http_url(val)
                elif key in _PRIORITY_CSV_MULTI_URL_FIELDS:
                    val = _join_list(val, is_urls=True)
                elif isinstance(val, (list, tuple)):
                    val = _join_list(val, is_urls=False)
                out[key] = spreadsheet_value(val)
            writer.writerow(out)
    return len(export_rows)


def write_priority_gaps_csv(rows: Iterable[dict[str, Any]], path: str | Path) -> int:
    """Write CSV-formula-safe company+department research gaps CSV."""
    gap_list = [r for r in (rows or []) if isinstance(r, dict)]
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=GAP_CSV_FIELDS)
        writer.writeheader()
        for row in gap_list:
            out: dict[str, Any] = {}
            for key in GAP_CSV_FIELDS:
                val = row.get(key)
                if key == "company_linkedin_url":
                    val = safe_http_url(val)
                elif key == "sample_job_urls":
                    val = _join_list(val, is_urls=True)
                elif isinstance(val, (list, tuple)):
                    val = _join_list(val, is_urls=False)
                out[key] = spreadsheet_value(val)
            writer.writerow(out)
    return len(gap_list)


def priority_summary_metrics(
    priority_rows: Iterable[dict[str, Any]],
    gap_rows: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Return a strictly counts-only dict safe for public GitHub Actions summaries (zero PII)."""
    prows = [r for r in (priority_rows or []) if isinstance(r, dict)]
    grows = [r for r in (gap_rows or []) if isinstance(r, dict)]

    # Support callers passing raw job-contact rows directly.
    if prows and "priority_tier" not in prows[0] and "open_jobs_count" not in prows[0]:
        prows = rollup_people(prows)

    tier_counts: Counter[str] = Counter()
    size_counts: Counter[str] = Counter()
    role_counts: Counter[str] = Counter()
    email_status_counts: Counter[str] = Counter()
    channel_counts: Counter[str] = Counter()

    actionable_count = 0
    excluded_count = 0
    restricted_count = 0
    recruiter_excluded_count = 0
    invalid_excluded_count = 0
    generic_excluded_count = 0
    verified_matched_count = 0
    verified_review_count = 0
    actionable_open_jobs_sum = 0

    for row in prows:
        tier = str(row.get("priority_tier") or "P9_needs_research")
        tier_counts[tier] += 1
        sb = str(row.get("size_bucket") or "unknown")
        if sb not in {"<30", "30+", "unknown"}:
            sb = "<30" if sb == "startup_lt30" else ("30+" if sb in {"mid_30_300", "enterprise_gt300"} else "unknown")
        size_counts[sb] += 1

        role = str(row.get("target_role") or "unknown")
        if role not in {"founder", "hiring_manager", "unknown"}:
            role = "hiring_manager" if role == "hiring_manager_or_ta" else "unknown"
        role_counts[role] += 1

        es = str(row.get("best_email_status") or "unknown")
        if es not in _VALID_EMAIL_STATUSES:
            es = "unknown"
        email_status_counts[es] += 1

        ch = str(row.get("channel") or "none")
        if ch not in {"email", "linkedin", "none"}:
            ch = "none"
        channel_counts[ch] += 1

        is_restricted = _is_truthy(row.get("restricted")) or tier == "EXCLUDED_restricted"
        if is_restricted:
            restricted_count += 1
        if es == "verified" and not is_restricted and not tier.startswith("EXCLUDED_"):
            if tier in {"P1_startup_verified_founder", "P4_hiring_manager_verified"}:
                verified_matched_count += 1
            elif tier in {"P3_startup_review_founder", "P6_hiring_manager_review", "P7_dept_lead_review"}:
                verified_review_count += 1
        if tier == "EXCLUDED_recruiter":
            recruiter_excluded_count += 1
        elif tier == "EXCLUDED_invalid":
            invalid_excluded_count += 1
        elif tier == "EXCLUDED_generic":
            generic_excluded_count += 1

        if row.get("actionable") is True and not is_restricted and not tier.startswith("EXCLUDED_"):
            actionable_count += 1
            try:
                actionable_open_jobs_sum += max(0, int(row.get("open_jobs_count") or 0))
            except (TypeError, ValueError):
                pass
        elif tier.startswith("EXCLUDED_") or is_restricted:
            excluded_count += 1

    gap_type_counts: Counter[str] = Counter()
    total_gaps = 0
    gap_open_jobs_total = 0
    for grow in grows:
        if grow.get("is_gap", True):
            total_gaps += 1
            gtype = str(grow.get("gap_type") or "no_contact_unknown_headcount")
            gap_type_counts[gtype] += 1
            try:
                gap_open_jobs_total += max(0, int(grow.get("open_jobs_count") or 0))
            except (TypeError, ValueError):
                pass

    return {
        "total_people_rows": len(prows),
        "actionable_count": actionable_count,
        "excluded_count": excluded_count,
        "restricted_count": restricted_count,
        "recruiter_excluded_count": recruiter_excluded_count,
        "invalid_excluded_count": invalid_excluded_count,
        "generic_excluded_count": generic_excluded_count,
        "verified_matched_count": verified_matched_count,
        "verified_review_count": verified_review_count,
        "actionable_open_jobs_sum": actionable_open_jobs_sum,
        "tier_counts": {k: tier_counts.get(k, 0) for k in TIER_ORDER if tier_counts.get(k, 0) > 0},
        "size_bucket_counts": {
            "<30": size_counts.get("<30", 0),
            "30+": size_counts.get("30+", 0),
            "unknown": size_counts.get("unknown", 0),
        },
        "target_role_counts": {
            "founder": role_counts.get("founder", 0),
            "hiring_manager": role_counts.get("hiring_manager", 0),
            "unknown": role_counts.get("unknown", 0),
        },
        "email_status_counts": {
            k: email_status_counts.get(k, 0)
            for k in ("verified", "mx_valid", "unverified", "invalid", "unknown")
        },
        "channel_counts": {
            "email": channel_counts.get("email", 0),
            "linkedin": channel_counts.get("linkedin", 0),
            "none": channel_counts.get("none", 0),
        },
        "gap_summary": {
            "total_gaps": total_gaps,
            "gap_open_jobs_total": gap_open_jobs_total,
            "no_contact_known_headcount": gap_type_counts.get("no_contact_known_headcount", 0),
            "no_contact_unknown_headcount": gap_type_counts.get("no_contact_unknown_headcount", 0),
            "headcount_conflict": gap_type_counts.get("headcount_conflict", 0),
            "no_domain": gap_type_counts.get("no_domain", 0),
            "all_restricted_gaps": gap_type_counts.get("all_restricted", 0),
        },
    }


def _md_cell(value: Any, *, max_len: int = 120) -> str:
    text = _text(value).replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


def render_digest_markdown(
    priority_rows: Iterable[dict[str, Any]],
    gap_rows: Iterable[dict[str, Any]] = (),
    top_n: int = 25,
) -> str:
    """Render a local-only operator Markdown digest (never upload to public CI)."""
    limit = max(1, int(top_n))
    all_prows = [r for r in (priority_rows or []) if isinstance(r, dict)]
    actionable = _filter_exportable(all_prows, include_excluded=False)[:limit]
    grows = [r for r in (gap_rows or []) if isinstance(r, dict) and r.get("is_gap", True)][:limit]
    metrics = priority_summary_metrics(all_prows, gap_rows)

    lines = [
        "# Local Outreach Priority Digest",
        "",
        "> **PRIVATE / LOCAL ONLY:** This digest contains contact PII (names, emails, LinkedIn URLs). "
        "Do **not** paste into logs or upload to public GitHub Actions artifacts.",
        "",
        "## Summary Counts",
        "",
        f"- Actionable contacts: **{metrics['actionable_count']}** "
        f"(excluded: {metrics['excluded_count']}, restricted: {metrics['restricted_count']}, "
        f"recruiter/HR: {metrics['recruiter_excluded_count']})",
        f"- Size split: `<30`={metrics['size_bucket_counts']['<30']} · "
        f"`30+`={metrics['size_bucket_counts']['30+']} · "
        f"`unknown`={metrics['size_bucket_counts']['unknown']}",
        f"- Mailbox status: verified={metrics['email_status_counts']['verified']} · "
        f"mx_valid={metrics['email_status_counts']['mx_valid']} · "
        f"unverified={metrics['email_status_counts']['unverified']}",
        f"- Research gaps: **{metrics['gap_summary']['total_gaps']}** "
        f"({metrics['gap_summary']['gap_open_jobs_total']} open jobs)",
        "",
        f"## Top {limit} Priority Contacts",
        "",
    ]

    if not actionable:
        lines.append("_No actionable contacts available._")
    else:
        lines.append("| # | Tier | Score | Company | Size | Contact | Title | Email / LinkedIn | Status | Jobs | Sample Roles |")
        lines.append("| ---: | :--- | ---: | :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- |")
        for idx, row in enumerate(actionable, start=1):
            contact_target = row.get("email") or safe_http_url(row.get("linkedin_url"))
            sample_roles = _join_list((row.get("sample_job_titles") or [])[:2])
            lines.append(
                f"| {idx} "
                f"| {_md_cell(row.get('priority_tier_label') or row.get('priority_tier'), max_len=40)} "
                f"| {row.get('priority_score', 0)} "
                f"| {_md_cell(row.get('company_name'), max_len=40)} "
                f"| {_md_cell(row.get('size_bucket'), max_len=12)} "
                f"| {_md_cell(row.get('contact_name') or '—', max_len=40)} "
                f"| {_md_cell(row.get('contact_title') or '—', max_len=45)} "
                f"| {_md_cell(contact_target or '—', max_len=60)} "
                f"| {_md_cell(row.get('best_email_status') or 'unknown', max_len=16)} "
                f"| {int(row.get('open_jobs_count') or 0)} "
                f"| {_md_cell(sample_roles or '—', max_len=70)} |"
            )

    lines.extend(["", f"## Top {limit} Company + Department Research Gaps", ""])
    if not grows:
        lines.append("_No uncontacted company/department gaps recorded._")
    else:
        lines.append("| # | Gap Score | Company | Domain | Department | Size | Open Jobs | Gap Type | Sample Roles |")
        lines.append("| ---: | ---: | :--- | :--- | :--- | :--- | ---: | :--- | :--- |")
        for idx, row in enumerate(grows, start=1):
            sample_roles = _join_list((row.get("sample_job_titles") or [])[:2])
            lines.append(
                f"| {idx} "
                f"| {int(row.get('gap_score') or 0)} "
                f"| {_md_cell(row.get('company_name'), max_len=40)} "
                f"| {_md_cell(row.get('domain') or '—', max_len=40)} "
                f"| {_md_cell(row.get('department'), max_len=32)} "
                f"| {_md_cell(row.get('size_bucket'), max_len=12)} "
                f"| {int(row.get('open_jobs_count') or 0)} "
                f"| {_md_cell(row.get('gap_type'), max_len=32)} "
                f"| {_md_cell(sample_roles or '—', max_len=70)} |"
            )

    lines.append("")
    return "\n".join(lines)


def format_priority_zoho_rows(
    priority_rows: Iterable[dict[str, Any]],
    *,
    include_excluded: bool = False,
) -> list[dict[str, Any]]:
    """Format priority rollup rows into flat Zoho Sheet dicts for an optional Priority tab."""
    export_rows = _filter_exportable(priority_rows, include_excluded=include_excluded)
    formatted: list[dict[str, Any]] = []
    for idx, row in enumerate(export_rows, start=1):
        sample_urls = row.get("sample_job_urls") or []
        source_urls = row.get("source_urls") or []
        enriched = {
            **row,
            "rank": row.get("rank") or idx,
            "priority_tier_label": row.get("priority_tier_label") or TIER_LABELS.get(
                str(row.get("priority_tier") or ""), str(row.get("priority_tier") or "")
            ),
            "primary_sample_job_url": sample_urls[0] if isinstance(sample_urls, (list, tuple)) and sample_urls else "",
            "primary_source_url": source_urls[0] if isinstance(source_urls, (list, tuple)) and source_urls else "",
            "restricted_label": "Yes" if _is_truthy(row.get("restricted")) else "No",
        }
        sheet_row: dict[str, Any] = {}
        for label, key in PRIORITY_ZOHO_COLUMNS:
            val = enriched.get(key)
            if key in _PRIORITY_ZOHO_URL_FIELDS:
                sheet_row[label] = safe_http_url(val)
            elif key in _PRIORITY_ZOHO_INT_FIELDS:
                try:
                    sheet_row[label] = int(val) if val is not None and str(val).strip() != "" else ""
                except (TypeError, ValueError):
                    sheet_row[label] = ""
            elif key == "priority_score":
                try:
                    sheet_row[label] = round(float(val), 2) if val is not None else 0.0
                except (TypeError, ValueError):
                    sheet_row[label] = 0.0
            elif isinstance(val, (list, tuple)):
                sheet_row[label] = spreadsheet_value(_join_list(val, is_urls=False))
            else:
                sheet_row[label] = spreadsheet_value(_text(val))
        formatted.append(sheet_row)
    return formatted
