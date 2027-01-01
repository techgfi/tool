"""Generate a self-contained offline HTML outreach dashboard from enrichment outputs."""

from __future__ import annotations

import argparse
import csv
import html
import json
import os
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from contact_matching import classify_size
from outreach_exports import CSV_FIELDS, JOB_FIELDS, QUEUES, annotate_queue, safe_http_url

DEFAULT_TITLE = "Growth For Impact"
TEMPLATES = Path(__file__).with_name("outreach_report")

PRIORITY_ORDER = ("p0", "p1", "p2", "p3")
PRIORITY_META = {
    "p0": ("P0", "Verified address", "Verified direct email in the company cache"),
    "p1": ("P1", "Connect on LinkedIn", "Named person with /in/ profile, no direct email"),
    "p2": ("P2", "Generic inbox", "Valid role inbox such as careers@ or hr@"),
    "p3": ("P3", "Needs research", "Unverified, invalid, or missing actionable lead"),
}

CONFIDENCE_ORDER = ("high", "medium", "low", "none")

SIZE_ORDER = ("startup_lt30", "mid_30_300", "enterprise_gt300", "unknown")

SOURCE_ORDER = (
    "jd_consensus", "site_crawl", "spa_extract", "web_discovery", "llm_extract",
    "apollo", "hunter", "snov", "getprospect", "enrow", "datagma", "minelead", "wikidata", "none",
)
SOURCE_LABELS = {
    "jd_consensus": "Job listing",
    "site_crawl": "Site Crawl",
    "spa_extract": "SPA / CMS",
    "web_discovery": "Public Web",
    "llm_extract": "LLM Extract",
    "apollo": "Apollo",
    "hunter": "Hunter",
    "snov": "Snov",
    "getprospect": "GetProspect",
    "enrow": "Enrow",
    "datagma": "Datagma",
    "minelead": "Minelead",
    "wikidata": "Wikidata",
    "none": "None",
    "other": "Other",
}

_SOURCE_ALIASES = {
    "jd_consensus": "jd_consensus",
    "jd_direct": "jd_consensus",
    "jd_founder": "jd_consensus",
    "jd_named_manager": "jd_consensus",
    "jd": "jd_consensus",
    "job_description": "jd_consensus",
    "site_crawl": "site_crawl",
    "site_name_match": "site_crawl",
    "company_site": "site_crawl",
    "site": "site_crawl",
    "website": "site_crawl",
    "jsonld": "site_crawl",
    "spa_next_data": "spa_extract",
    "spa_next_data_route": "spa_extract",
    "spa_rsc": "spa_extract",
    "spa_nuxt_data": "spa_extract",
    "spa_nuxt_state": "spa_extract",
    "spa_sveltekit": "spa_extract",
    "spa_remix": "spa_extract",
    "spa_astro_island": "spa_extract",
    "spa_gatsby": "spa_extract",
    "spa_json_island": "spa_extract",
    "spa_wp_json_pages": "spa_extract",
    "spa_wp_json_users": "spa_extract",
    "github_public": "web_discovery",
    "web_search": "web_discovery",
    "web_press_release": "web_discovery",
    "web_linkedin": "web_discovery",
    "llm_jd": "llm_extract",
    "llm_site": "llm_extract",
    "apollo": "apollo",
    "hunter": "hunter",
    "snov": "snov",
    "snov_io": "snov",
    "getprospect": "getprospect",
    "getprospect_find": "getprospect",
    "getprospect_verify": "getprospect",
    "enrow": "enrow",
    "datagma": "datagma",
    "minelead": "minelead",
    "wikidata": "wikidata",
    "": "none",
    "none": "none",
}

_MAIL_PROVIDER_CANON = {
    "microsoft 365": "Microsoft 365",
    "m365": "Microsoft 365",
    "google workspace": "Google Workspace",
    "proofpoint": "Proofpoint",
    "mimecast": "Mimecast",
    "fastmail": "Fastmail",
    "proton": "Proton",
    "zoho": "Zoho",
    "custom": "Custom",
}

_MX_KNOWN_RE = re.compile(
    r"\bmx:(Microsoft 365|Google Workspace|Proofpoint|Mimecast|Fastmail|Proton|Zoho|custom)(?=$|[\s;,|])",
    re.I,
)
_MX_GENERIC_RE = re.compile(r"\bmx:([A-Za-z][A-Za-z0-9_\-]{1,24})(?=$|[\s;,|])")
_MX_ERROR_TOKENS = {
    "timeout",
    "readtimeout",
    "connecttimeout",
    "connectionerror",
    "httperror",
    "requestexception",
    "error",
    "valueerror",
    "jsondecodeerror",
}

_SAFE_EMAIL_RE = re.compile(r"^[A-Za-z0-9._+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,63}$")
_PLACEHOLDER_RE = re.compile(r"__([A-Z0-9_]+)__")


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _parse_int(value: Any, default: int | None = None) -> int | None:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    text = str(value).strip().replace(",", "")
    if not text:
        return default
    try:
        return int(float(text))
    except (ValueError, OverflowError):
        return default


def _parse_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "y"}:
        return True
    if text in {"false", "0", "no", "n"}:
        return False
    return None


def _safe_http_url(raw: Any) -> str:
    return safe_http_url(raw)


def _is_safe_email(raw: Any) -> bool:
    if raw is None:
        return False
    text = str(raw)
    if any(ch in text for ch in ("\r", "\n", "\x00")):
        return False
    low = text.lower()
    if "%0a" in low or "%0d" in low or "%00" in low:
        return False
    return bool(_SAFE_EMAIL_RE.match(text.strip()))


def _safe_mailto_url(email: Any, subject: str = "", body: str = "") -> str:
    """Build an injection-safe mailto: URI, returning empty string if email is invalid."""
    if not _is_safe_email(email):
        return ""
    clean_email = str(email).strip()
    clean_subject = re.sub(r"[\r\n\x00]+", " ", subject or "").strip()
    clean_body = (body or "").replace("\x00", "")
    params: list[str] = []
    if clean_subject:
        params.append(f"subject={quote(clean_subject, safe='')}")
    if clean_body:
        params.append(f"body={quote(clean_body, safe='')}")
    return f"mailto:{quote(clean_email, safe='@._+-')}" + (f"?{'&'.join(params)}" if params else "")


def _safe_json_for_script(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _normalize_confidence(value: Any) -> str:
    val = _str(value).lower()
    return val if val in CONFIDENCE_ORDER else "none"


def _normalize_size(value: Any, employee_count: int | None) -> str:
    val = _str(value).lower()
    if val in SIZE_ORDER:
        return val
    if employee_count is not None:
        return classify_size(employee_count)[0]
    return "unknown"


def _normalize_source(value: Any) -> str:
    raw = _str(value).lower()
    if raw in _SOURCE_ALIASES:
        return _SOURCE_ALIASES[raw]
    return "other"


def _canonical_mail_provider(raw: Any) -> str:
    val = _str(raw)
    if not val:
        return ""
    return _MAIL_PROVIDER_CANON.get(val.lower(), val)


def _extract_mail_provider_from_notes(notes: str) -> str:
    if not notes:
        return ""
    m = _MX_KNOWN_RE.search(notes)
    if m:
        return _canonical_mail_provider(m.group(1))
    m2 = _MX_GENERIC_RE.search(notes)
    if m2:
        token = m2.group(1).strip()
        if token.lower() not in _MX_ERROR_TOKENS and not token.lower().endswith("error"):
            return _canonical_mail_provider(token)
    return ""


def _parse_alt_contacts(row: dict[str, Any]) -> tuple[list[dict[str, str]], bool]:
    """Return (sanitized alternate contacts list, parse_error flag)."""
    raw_json = row.get("alt_contacts_json")
    items: Any = None
    parse_error = False

    if isinstance(raw_json, str) and raw_json.strip():
        try:
            items = json.loads(raw_json)
        except (ValueError, TypeError):
            parse_error = True
            items = []
    elif isinstance(raw_json, list):
        items = raw_json
    elif isinstance(row.get("alt_contacts"), list):
        items = row.get("alt_contacts")
    else:
        items = []

    if not isinstance(items, list):
        return [], True

    cleaned: list[dict[str, str]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        cleaned.append(
            {
                "name": _str(entry.get("name")),
                "title": _str(entry.get("title")),
                "email": _str(entry.get("email")),
                "email_status": _str(entry.get("email_status") or entry.get("verified")),
                "linkedin_url": _safe_http_url(entry.get("linkedin_url")),
                "provider": _str(entry.get("provider")),
            }
        )
    return cleaned, parse_error


def _classify_priority(
    *,
    primary_name: str,
    primary_email: str,
    primary_email_type: str,
    primary_email_verified: str,
    primary_linkedin_url: str,
    mx_valid: bool | None,
    is_direct_email: bool,
    is_verified_or_mx: bool,
) -> str:
    if is_direct_email and primary_email_verified == "verified" and mx_valid is not False:
        return "p0"
    if primary_name and primary_linkedin_url and "linkedin.com/in/" in primary_linkedin_url.lower():
        return "p1"
    if (
        primary_email
        and primary_email_type == "general_inbox"
        and primary_email_verified != "invalid"
        and mx_valid is not False
    ):
        return "p2"
    return "p3"


def _parse_source_urls(raw: Any) -> list[str]:
    items: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                items = json.loads(text)
            except (ValueError, TypeError):
                return []
        else:
            items = [part.strip() for part in text.split(",") if part.strip()]
    if not isinstance(items, list):
        return []
    return [url for u in items if (url := _safe_http_url(u))]


def _review_email_status(row: dict[str, Any]) -> str:
    explicit = _str(row.get("review_email_verified") or row.get("review_email_status")).lower()
    if explicit:
        return explicit
    primary = _str(row.get("primary_email")).lower()
    review = _str(row.get("review_email")).lower()
    if primary and review and primary != review:
        return "unknown"
    return _str(row.get("email_status") or row.get("primary_email_verified")).lower() or "unknown"


def _normalize_row(raw: dict[str, Any]) -> dict[str, Any]:
    emp_count = _parse_int(raw.get("employee_count"), None)
    jobs_30d = _parse_int(raw.get("jobs_30d"), 0)
    if jobs_30d is None or jobs_30d < 0:
        jobs_30d = 0

    domain = _str(raw.get("domain"))
    company_name = _str(raw.get("company_name")) or domain or "Unknown company"
    company_website = _safe_http_url(raw.get("company_website"))
    size_bucket = _normalize_size(raw.get("size_bucket"), emp_count)
    confidence = _normalize_confidence(raw.get("confidence"))
    source_raw = _str(raw.get("source_provider"))
    source_bucket = _normalize_source(source_raw)

    primary_name = _str(raw.get("primary_name"))
    primary_email = "" if raw.get("primary_email") is None else str(raw.get("primary_email")).strip()
    primary_email_safe = _is_safe_email(primary_email)
    primary_email_type = _str(raw.get("primary_email_type")).lower() or ("none" if not primary_email else "direct_named")
    primary_email_verified = _str(raw.get("primary_email_verified")).lower() or "unknown"
    primary_li = _safe_http_url(raw.get("primary_linkedin_url"))
    company_li = _safe_http_url(raw.get("company_linkedin_url"))
    mx_valid = _parse_bool(raw.get("mx_valid"))
    notes = _str(raw.get("notes"))
    last_error = _str(raw.get("last_error"))
    mail_provider = _extract_mail_provider_from_notes(notes)

    alts, alt_parse_err = _parse_alt_contacts(raw)
    alt_count_raw = _parse_int(raw.get("alt_contacts_count"), None)
    alt_count = alt_count_raw if alt_count_raw is not None and alt_count_raw >= len(alts) else len(alts)

    is_direct_email = primary_email_safe and primary_email_type not in {"none", "general_inbox"}
    is_linkedin_only = (not primary_email) and bool(primary_li)
    is_actionable = is_direct_email and primary_email_verified == "verified" and mx_valid is not False
    is_verified_or_mx = bool(primary_email) and (
        primary_email_verified in {"verified", "mx_valid"} or (primary_email_verified == "unknown" and mx_valid is True)
    )
    priority = _classify_priority(
        primary_name=primary_name,
        primary_email=primary_email,
        primary_email_type=primary_email_type,
        primary_email_verified=primary_email_verified,
        primary_linkedin_url=primary_li,
        mx_valid=mx_valid,
        is_direct_email=is_direct_email,
        is_verified_or_mx=is_verified_or_mx,
    )
    notes_lower = notes.lower()
    needs_review = (
        confidence in {"low", "none"}
        or bool(last_error)
        or alt_parse_err
        or primary_email_verified in {"unverified", "invalid"}
        or (bool(primary_email) and primary_email_type == "general_inbox")
        or ("fuzzy" in notes_lower)
        or ("20-45" in notes_lower)
    )

    job_fields = {}
    if "job_id" in raw:
        job_fields = {k: _str(raw.get(k)) for k in (
            "source_table", "job_id", "contact_index", "job_title", "department", "location", "published_at",
            "expiry_date", "match_status", "match_evidence", "review_email", "review_name", "review_title",
            "mapped_department",
        )}
        job_fields["review_email_verified"] = _review_email_status(raw)
        job_fields["job_url"] = _safe_http_url(raw.get("job_url"))
        job_fields["restricted"] = _parse_bool(raw.get("restricted")) is True
        job_fields["recipient_restricted"] = _parse_bool(raw.get("recipient_restricted")) is True
    return {
        **job_fields,
        "updated_at": _str(raw.get("updated_at")),
        "review_name": _str(raw.get("review_name")),
        "review_title": _str(raw.get("review_title")),
        "review_email_verified": _review_email_status(raw),
        "mapped_department": _str(raw.get("mapped_department")),
        "source_urls": _parse_source_urls(raw.get("source_urls")),
        "priority_tier": _str(raw.get("priority_tier")),
        "priority_score": _parse_int(raw.get("priority_score"), None),
        "domain": domain,
        "company_name": company_name,
        "company_website": company_website,
        "jobs_30d": jobs_30d,
        "employee_count": emp_count,
        "employee_min": _parse_int(raw.get("employee_min"), None),
        "employee_max": _parse_int(raw.get("employee_max"), None),
        "headcount_source": _str(raw.get("headcount_source")),
        "size_bucket": size_bucket,
        "target_role": _str(raw.get("target_role")).lower() or "unknown",
        "primary_name": primary_name,
        "primary_title": _str(raw.get("primary_title")),
        "primary_email": primary_email,
        "primary_email_safe": primary_email_safe,
        "primary_email_type": primary_email_type,
        "primary_email_verified": primary_email_verified,
        "primary_linkedin_url": primary_li,
        "company_linkedin_url": company_li,
        "mx_valid": mx_valid,
        "mail_provider": mail_provider,
        "source_provider": source_raw,
        "source_bucket": source_bucket,
        "source_label": SOURCE_LABELS.get(source_bucket, source_raw or "None")
        if source_bucket != "other"
        else (source_raw.replace("_", " ").title() if source_raw else "Other"),
        "confidence": confidence,
        "priority": priority,
        "alt_contacts_count": alt_count,
        "alt_contacts": alts,
        "alt_parse_error": alt_parse_err,
        "notes": notes,
        "last_error": last_error,
        "is_direct_email": is_direct_email,
        "is_linkedin_only": is_linkedin_only,
        "is_actionable": is_actionable,
        "is_verified_or_mx": is_verified_or_mx,
        "needs_review": needs_review,
    }


def _compute_metrics(rows: list[dict[str, Any]], summary: dict[str, Any] | None) -> dict[str, Any]:
    total_domains = len(rows)
    jobs_covered = sum(r["jobs_30d"] for r in rows)
    actionable = sum(1 for r in rows if r["is_actionable"])
    direct_emails = sum(1 for r in rows if r["is_direct_email"])
    any_emails = sum(1 for r in rows if r["primary_email"])
    general_inboxes = any_emails - direct_emails
    verified_or_mx = sum(1 for r in rows if r["is_verified_or_mx"])
    domains_mx_valid = sum(1 for r in rows if r["mx_valid"] is True)
    linkedin_only = sum(1 for r in rows if r["is_linkedin_only"])
    high_conf = sum(1 for r in rows if r["confidence"] == "high")
    needs_review = sum(1 for r in rows if r["needs_review"])
    missing_headcount = sum(1 for r in rows if r["employee_count"] is None)
    error_domains = sum(1 for r in rows if r["last_error"])

    conf_counts = Counter(r["confidence"] for r in rows)
    size_counts = Counter(r["size_bucket"] for r in rows)
    source_counts = Counter(r["source_bucket"] for r in rows)
    priority_counts = Counter(r["priority"] for r in rows)

    summary_dict = summary if isinstance(summary, dict) else {}
    live_jobs_summary = _parse_int(summary_dict.get("live_jobs"), None)
    skipped_no_domain = _parse_int(summary_dict.get("skipped_no_domain"), 0) or 0
    skipped_fresh = _parse_int(summary_dict.get("skipped_fresh_or_override"), 0) or 0

    raw_mail_providers = summary_dict.get("mail_providers")
    mail_provider_counts: Counter[str] = Counter()
    mail_providers_from_notes = False
    if isinstance(raw_mail_providers, dict) and raw_mail_providers:
        for k, v in raw_mail_providers.items():
            cnt = _parse_int(v, 0) or 0
            label = _canonical_mail_provider(k)
            if label and cnt > 0:
                mail_provider_counts[label] += cnt
    else:
        mail_providers_from_notes = True
        for r in rows:
            if r["mail_provider"]:
                mail_provider_counts[r["mail_provider"]] += 1

    raw_hc_sources = summary_dict.get("headcount_sources")
    headcount_sources: Counter[str] = Counter()
    if isinstance(raw_hc_sources, dict) and raw_hc_sources:
        for k, v in raw_hc_sources.items():
            cnt = _parse_int(v, 0) or 0
            key = _str(k).lower() or "none"
            if key != "none" and cnt > 0:
                headcount_sources[key] += cnt
    else:
        for r in rows:
            if r["employee_count"] is not None:
                key = r["headcount_source"].lower() or "unspecified"
                headcount_sources[key] += 1

    conflict_domains = headcount_sources.get("conflict", 0) or sum(
        1 for r in rows if r["headcount_source"].lower() == "conflict"
    )
    review_checks = summary_dict.get("review_email_checks")
    if isinstance(review_checks, dict) and "verified" in review_checks:
        verified_review_emails = _parse_int(review_checks.get("verified"), 0) or 0
    else:
        verified_review_emails = len({
            r["review_email"].lower() for r in rows
            if r.get("review_email") and r.get("review_email_verified") == "verified"
            and r.get("match_status") in {"job_lead", "department_lead"}
        })
    priority_dict = summary_dict.get("priority") if isinstance(summary_dict.get("priority"), dict) else {}
    raw_credits_ep = summary_dict.get("credits_by_endpoint")
    credits_by_endpoint = (
        [(str(k), v) for k, v in sorted(raw_credits_ep.items()) if v]
        if isinstance(raw_credits_ep, dict) else []
    )
    companies_processed = _parse_int(summary_dict.get("companies_processed"), None)

    return {
        "total_domains": total_domains,
        "jobs_covered": jobs_covered,
        "live_jobs_summary": live_jobs_summary,
        "skipped_no_domain": skipped_no_domain,
        "skipped_fresh": skipped_fresh,
        "companies_processed": companies_processed,
        "actionable": actionable,
        "direct_emails": direct_emails,
        "any_emails": any_emails,
        "general_inboxes": general_inboxes,
        "verified_or_mx": verified_or_mx,
        "domains_mx_valid": domains_mx_valid,
        "linkedin_only": linkedin_only,
        "high_conf": high_conf,
        "needs_review": needs_review,
        "missing_headcount": missing_headcount,
        "conflict_domains": conflict_domains,
        "verified_review_emails": verified_review_emails,
        "free_headcount_hits": _parse_int(summary_dict.get("free_headcount_hits"), None),
        "wikidata_hits": _parse_int(summary_dict.get("wikidata_hits"), None),
        "spa_cms_hits": _parse_int(summary_dict.get("spa_cms_hits"), None),
        "web_discovery_hits": _parse_int(summary_dict.get("web_discovery_hits"), None),
        "hunter_verifications": _parse_int(summary_dict.get("hunter_verifications"), None),
        "credits_by_endpoint": credits_by_endpoint,
        "priority_tiers": (
            dict(sorted(priority_dict["tier_counts"].items()))
            if isinstance(priority_dict.get("tier_counts"), dict) else {}
        ),
        "priority_email_statuses": (
            dict(sorted(priority_dict["email_status_counts"].items()))
            if isinstance(priority_dict.get("email_status_counts"), dict) else {}
        ),
        "error_domains": error_domains,
        "conf_counts": {k: conf_counts.get(k, 0) for k in CONFIDENCE_ORDER},
        "size_counts": {k: size_counts.get(k, 0) for k in SIZE_ORDER},
        "priority_counts": {k: priority_counts.get(k, 0) for k in PRIORITY_ORDER},
        "source_counts": dict(source_counts),
        "mail_providers": sorted(mail_provider_counts.items(), key=lambda kv: (-kv[1], kv[0].lower())),
        "mail_providers_from_notes": mail_providers_from_notes,
        "headcount_sources": sorted(headcount_sources.items(), key=lambda kv: (-kv[1], kv[0])),
    }


def _pct(part: int, whole: int) -> str:
    if whole <= 0:
        return "0%"
    val = (part / whole) * 100
    if val == 0:
        return "0%"
    if val < 1:
        return "<1%"
    return f"{round(val)}%"


def _pct_num(part: int, whole: int) -> float:
    if whole <= 0:
        return 0.0
    return max(0.0, min(100.0, (part / whole) * 100.0))


def _render_segmented_svg(segments: list[tuple[str, int, str]], total: int, aria_label: str) -> str:
    """Render a crisp rounded horizontal stacked bar as pure inline SVG."""
    width = 360
    height = 14
    if total <= 0:
        return (
            f'<svg class="seg-bar" viewBox="0 0 {width} {height}" preserveAspectRatio="none" '
            f'role="img" aria-label="{_esc(aria_label)}">'
            f'<rect x="0" y="0" width="{width}" height="{height}" rx="4" class="seg-empty"/>'
            f"</svg>"
        )

    clip_id = "clip-" + re.sub(r"[^a-z0-9]+", "-", aria_label.lower()).strip("-")
    rects: list[str] = []
    x = 0.0
    active = [(key, count, color_cls) for key, count, color_cls in segments if count > 0]
    gap = 2.0 if len(active) > 1 else 0.0
    usable_width = width - gap * (len(active) - 1)

    for idx, (label, count, color_cls) in enumerate(active):
        seg_w = (count / total) * usable_width
        if idx == len(active) - 1:
            seg_w = max(0.0, width - x)
        else:
            seg_w = max(2.0, seg_w)
        rects.append(
            f'<rect x="{x:.2f}" y="0" width="{seg_w:.2f}" height="{height}" class="{_esc(color_cls)}">'
            f"<title>{_esc(label)}: {count} ({_pct(count, total)})</title>"
            f"</rect>"
        )
        x += seg_w + gap

    return (
        f'<svg class="seg-bar" viewBox="0 0 {width} {height}" preserveAspectRatio="none" '
        f'role="img" aria-label="{_esc(aria_label)}">'
        f'<defs><clipPath id="{clip_id}"><rect x="0" y="0" width="{width}" height="{height}" rx="4"/></clipPath></defs>'
        f'<g clip-path="url(#{clip_id})">{"".join(rects)}</g>'
        f"</svg>"
    )


def _render_charts(metrics: dict[str, Any]) -> str:
    total = metrics["total_domains"]

    conf_spec = [
        ("high", "High", "fill-emerald"),
        ("medium", "Medium", "fill-teal"),
        ("low", "Low", "fill-ochre"),
        ("none", "None", "fill-muted"),
    ]
    conf_svg = _render_segmented_svg(
        [(label, metrics["conf_counts"][key], cls) for key, label, cls in conf_spec],
        total,
        "Confidence distribution",
    )
    conf_legend = "".join(
        f'<li class="legend-row">'
        f'<span class="legend-key"><span class="swatch {cls}" aria-hidden="true"></span>{_esc(label)}</span>'
        f'<span class="legend-val">{metrics["conf_counts"][key]}'
        f'<span class="legend-pct">{_pct(metrics["conf_counts"][key], total)}</span></span>'
        f"</li>"
        for key, label, cls in conf_spec
    )

    size_spec = [
        ("startup_lt30", "<30 Founders", "fill-emerald"),
        ("mid_30_300", "30–300 Mid", "fill-teal"),
        ("enterprise_gt300", ">300 Enterprise", "fill-slate"),
        ("unknown", "Unknown", "fill-muted"),
    ]
    size_svg = _render_segmented_svg(
        [(label, metrics["size_counts"][key], cls) for key, label, cls in size_spec],
        total,
        "Company size split",
    )
    size_legend = "".join(
        f'<li class="legend-row">'
        f'<span class="legend-key"><span class="swatch {cls}" aria-hidden="true"></span>{_esc(label)}</span>'
        f'<span class="legend-val">{metrics["size_counts"][key]}'
        f'<span class="legend-pct">{_pct(metrics["size_counts"][key], total)}</span></span>'
        f"</li>"
        for key, label, cls in size_spec
    )

    src_colors = {
        "jd_consensus": "fill-emerald",
        "site_crawl": "fill-teal",
        "spa_extract": "fill-teal",
        "web_discovery": "fill-moss",
        "llm_extract": "fill-plum",
        "apollo": "fill-slate",
        "hunter": "fill-moss",
        "snov": "fill-ochre",
        "getprospect": "fill-emerald",
        "enrow": "fill-teal",
        "datagma": "fill-slate-soft",
        "minelead": "fill-ochre",
        "wikidata": "fill-plum",
        "none": "fill-muted",
        "other": "fill-slate-soft",
    }
    optional_sources = {"wikidata", "spa_extract", "web_discovery", "llm_extract", "getprospect", "enrow", "datagma", "minelead"}
    src_keys = [
        k for k in SOURCE_ORDER
        if k not in optional_sources or metrics["source_counts"].get(k, 0) > 0
    ]
    if metrics["source_counts"].get("other", 0) > 0:
        src_keys.append("other")

    src_rows = []
    for key in src_keys:
        cnt = metrics["source_counts"].get(key, 0)
        w = _pct_num(cnt, total)
        label = SOURCE_LABELS.get(key, key)
        bar_cls = src_colors.get(key, "fill-muted")
        src_rows.append(
            f'<li class="source-row">'
            f'<span class="source-label">{_esc(label)}</span>'
            f'<svg class="mini-bar" viewBox="0 0 120 8" preserveAspectRatio="none" aria-hidden="true">'
            f'<rect x="0" y="0" width="120" height="8" rx="3" class="seg-empty"/>'
            f'<rect x="0" y="0" width="{(w * 1.2):.2f}" height="8" rx="3" class="{bar_cls}"/>'
            f"</svg>"
            f'<span class="legend-val">{cnt}<span class="legend-pct">{_pct(cnt, total)}</span></span>'
            f"</li>"
        )

    founders_cnt = metrics["size_counts"]["startup_lt30"]
    return (
        '<section class="charts-grid" aria-label="Enrichment breakdown">'
        '<div class="panel">'
        '<div class="panel-head">'
        '<h2 class="panel-title">Confidence distribution</h2>'
        f'<span class="panel-meta">{metrics["high_conf"]} high</span>'
        "</div>"
        f"{conf_svg}"
        f'<ul class="legend-list">{conf_legend}</ul>'
        "</div>"
        '<div class="panel">'
        '<div class="panel-head">'
        '<h2 class="panel-title">Company size split</h2>'
        f'<span class="panel-meta">{founders_cnt} {"founder" if founders_cnt == 1 else "founders"}</span>'
        "</div>"
        f"{size_svg}"
        f'<ul class="legend-list">{size_legend}</ul>'
        "</div>"
        '<div class="panel">'
        '<div class="panel-head">'
        '<h2 class="panel-title">Source mix</h2>'
        f'<span class="panel-meta">{total} domains</span>'
        "</div>"
        f'<ul class="source-list">{"".join(src_rows)}</ul>'
        "</div>"
        "</section>"
    )


def _render_diagnostics(metrics: dict[str, Any], summary: dict[str, Any] | None) -> str:
    total = metrics["total_domains"]
    mx_items = metrics["mail_providers"]
    mx_total = sum(cnt for _, cnt in mx_items) or total
    mx_colors = {
        "Microsoft 365": "fill-slate",
        "Google Workspace": "fill-emerald",
        "Proofpoint": "fill-teal",
        "Zoho": "fill-ochre",
        "Mimecast": "fill-moss",
        "Proton": "fill-plum",
        "Fastmail": "fill-teal",
        "Custom": "fill-muted",
    }

    if mx_items:
        mx_rows = "".join(
            f'<li class="source-row mx-row">'
            f'<span class="source-label">{_esc(name)}</span>'
            f'<svg class="mini-bar" viewBox="0 0 120 8" preserveAspectRatio="none" aria-hidden="true">'
            f'<rect x="0" y="0" width="120" height="8" rx="3" class="seg-empty"/>'
            f'<rect x="0" y="0" width="{(_pct_num(cnt, mx_total) * 1.2):.2f}" height="8" rx="3" class="{mx_colors.get(name, "fill-slate-soft")}"/>'
            f"</svg>"
            f'<span class="legend-val">{cnt}<span class="legend-pct">{_pct(cnt, mx_total)}</span></span>'
            f"</li>"
            for name, cnt in mx_items
        )
        mx_body = f'<ul class="source-list">{mx_rows}</ul>'
    else:
        mx_body = '<p class="diag-empty">No mail provider hints recorded in summary JSON or CSV notes.</p>'

    mx_meta = "Parsed from CSV notes" if metrics["mail_providers_from_notes"] and mx_items else f"{mx_total} MX detected" if mx_items else "No data"

    hc_pills = ""
    if metrics["headcount_sources"]:
        hc_chips = "".join(
            f'<span class="hc-chip">{_esc(src)} <strong>{cnt}</strong></span>'
            for src, cnt in metrics["headcount_sources"]
        )
        hc_pills = f'<div class="hc-row">{hc_chips}</div>'

    summary_dict = summary if isinstance(summary, dict) else {}
    enabled = summary_dict.get("providers_enabled") if isinstance(summary_dict.get("providers_enabled"), dict) else {}
    spent = summary_dict.get("credits_spent_this_run") if isinstance(summary_dict.get("credits_spent_this_run"), dict) else {}
    used = summary_dict.get("credits_used") if isinstance(summary_dict.get("credits_used"), dict) else {}
    limits = (
        summary_dict.get("credit_limits")
        if isinstance(summary_dict.get("credit_limits"), dict)
        else (summary_dict.get("monthly_limits") if isinstance(summary_dict.get("monthly_limits"), dict) else {})
    )
    statuses = summary_dict.get("provider_status") if isinstance(summary_dict.get("provider_status"), dict) else {}
    upsert_errors = _parse_int(summary_dict.get("upsert_errors"), None)

    prov_names = list(dict.fromkeys(list(enabled.keys()) + list(spent.keys()) + list(used.keys()) + list(limits.keys()) + list(statuses.keys())))
    prov_html = ""
    if prov_names:
        items: list[str] = []
        for pname in prov_names:
            state_txt = "Active" if enabled.get(pname) else ("Off" if pname in enabled else "")
            if statuses.get(pname):
                state_txt = _str(statuses.get(pname))
            credit_parts: list[str] = []
            if pname in spent:
                credit_parts.append(f"{spent[pname]} run")
            if pname in used and pname in limits:
                credit_parts.append(f"{used[pname]}/{limits[pname]} mo")
            elif pname in limits:
                credit_parts.append(f"cap {limits[pname]}/mo")
            detail = " · ".join(p for p in (state_txt, ", ".join(credit_parts)) if p) or "Configured"
            dot_cls = "dot-on" if enabled.get(pname) else "dot-off"
            items.append(
                f'<div class="prov-item">'
                f'<span class="prov-name"><span class="prov-dot {dot_cls}" aria-hidden="true"></span>{_esc(pname.title())}</span>'
                f'<span class="prov-detail">{_esc(detail)}</span>'
                f"</div>"
            )
        prov_html = f'<div class="prov-grid">{"".join(items)}</div>'

    if metrics["credits_by_endpoint"]:
        ep_chips = "".join(
            f'<span class="hc-chip">{_esc(ep)} <strong>{_esc(val)}</strong></span>'
            for ep, val in metrics["credits_by_endpoint"]
        )
        prov_html += f'<div class="hc-row">{ep_chips}</div>'

    source_chips: list[str] = []
    denom = metrics.get("companies_processed")
    for label, key in (
        ("Free headcount", "free_headcount_hits"),
        ("Wikidata", "wikidata_hits"),
        ("SPA/CMS", "spa_cms_hits"),
        ("Web discovery", "web_discovery_hits"),
    ):
        val = metrics.get(key)
        if val is not None:
            txt = f"{val}/{denom}" if denom else str(val)
            source_chips.append(f'<span class="hc-chip">{_esc(label)} <strong>{_esc(txt)}</strong></span>')
    if metrics.get("hunter_verifications") is not None:
        source_chips.append(
            f'<span class="hc-chip">Hunter email-verifier checks <strong>{metrics["hunter_verifications"]}</strong></span>'
        )
    for k, v in metrics.get("priority_tiers", {}).items():
        source_chips.append(f'<span class="hc-chip">{_esc(k)} <strong>{_esc(v)}</strong></span>')
    for k, v in metrics.get("priority_email_statuses", {}).items():
        source_chips.append(f'<span class="hc-chip">priority:{_esc(k)} <strong>{_esc(v)}</strong></span>')
    if source_chips:
        hc_pills += f'<div class="hc-row">{"".join(source_chips)}</div>'

    health_cells = [
        ("Missing headcount", f"{metrics['missing_headcount']:,}", _pct(metrics["missing_headcount"], total), metrics["missing_headcount"] > 0),
        ("Headcount conflicts", f"{metrics['conflict_domains']:,}", "role conflict", metrics["conflict_domains"] > 0),
        ("Domains with errors", f"{metrics['error_domains']:,}", _pct(metrics["error_domains"], total), metrics["error_domains"] > 0),
        ("MX valid domains", f"{metrics['domains_mx_valid']:,}", _pct(metrics["domains_mx_valid"], total), False),
    ]
    if metrics["verified_review_emails"] > 0 or isinstance(summary_dict.get("review_email_checks"), dict):
        health_cells.append(
            ("Verified review emails", f"{metrics['verified_review_emails']:,}", "role unconfirmed", False)
        )
    if upsert_errors is not None:
        health_cells.append(("Upsert errors", f"{upsert_errors:,}", "DB write", upsert_errors > 0))

    health_html = "".join(
        f'<div class="health-stat">'
        f'<div class="health-label">{_esc(lbl)}</div>'
        f'<div class="health-val{" is-warn" if warn else ""}">{_esc(val)} <span class="health-pct">{_esc(sub)}</span></div>'
        f"</div>"
        for lbl, val, sub, warn in health_cells
    )

    return (
        '<section class="diag-grid" aria-label="Data health and mail provider diagnostics">'
        '<div class="panel">'
        '<div class="panel-head">'
        '<h2 class="panel-title">Mail providers</h2>'
        f'<span class="panel-meta">{_esc(mx_meta)}</span>'
        "</div>"
        f"{mx_body}"
        "</div>"
        '<div class="panel">'
        '<div class="panel-head">'
        '<h2 class="panel-title">Data health &amp; API status</h2>'
        f'<span class="panel-meta">{total - metrics["missing_headcount"]} with headcount</span>'
        "</div>"
        f'<div class="health-grid">{health_html}</div>'
        f"{hc_pills}"
        f"{prov_html}"
        "</div>"
        "</section>"
    )


def _render_kpis(metrics: dict[str, Any], *, job_rows_count: int | None = None) -> str:
    total = metrics["total_domains"]
    jobs_shown = job_rows_count if job_rows_count is not None else metrics["jobs_covered"]
    jobs_sub = "live job rows in report" if job_rows_count is not None else "covered by report rows"
    if metrics["live_jobs_summary"] is not None:
        if metrics["live_jobs_summary"] != jobs_shown or metrics["skipped_no_domain"]:
            parts = [f"{metrics['live_jobs_summary']} live total"]
            if metrics["skipped_no_domain"]:
                parts.append(f"{metrics['skipped_no_domain']} no domain")
            jobs_sub = ", ".join(parts)
        else:
            jobs_sub = "100% domain-matched"

    domains_sub = (
        f"{metrics['skipped_fresh']} fresh / override skipped"
        if metrics["skipped_fresh"] > 0
        else "unique companies"
    )
    direct_sub = (
        f"{metrics['general_inboxes']} general inbox"
        if metrics["general_inboxes"] > 0
        else f"{_pct(metrics['direct_emails'], total)} of domains"
    )
    verified_sub = f"{metrics['domains_mx_valid']} domains MX valid"
    actionable_sub = f"{_pct(metrics['actionable'], total)} outreach ready"
    li_only_sub = "email still needed"

    cards = [
        ("Live jobs covered", f"{jobs_shown:,}", jobs_sub, False),
        ("Unique domains", f"{total:,}", domains_sub, False),
        ("Actionable contacts", f"{metrics['actionable']:,}", actionable_sub, True),
        ("Direct named emails", f"{metrics['direct_emails']:,}", direct_sub, False),
        ("Verified / MX valid", f"{metrics['verified_or_mx']:,}", verified_sub, False),
        ("LinkedIn-only leads", f"{metrics['linkedin_only']:,}", li_only_sub, False),
    ]
    cells = "".join(
        f'<div class="kpi-cell{" kpi-accent" if accent else ""}">'
        f'<div class="kpi-label">{_esc(label)}</div>'
        f'<div class="kpi-value">{_esc(value)}</div>'
        f'<div class="kpi-sub">{_esc(sub)}</div>'
        f"</div>"
        for label, value, sub, accent in cards
    )
    return f'<section class="kpi-strip" aria-label="Key metrics">{cells}</section>'


def _render_footer_meta(summary: dict[str, Any] | None) -> str:
    if not isinstance(summary, dict):
        return "<span>Self-contained offline report.</span>"

    parts: list[str] = []
    enabled = summary.get("providers_enabled")
    if isinstance(enabled, dict):
        active = [k.title() for k, v in enabled.items() if v]
        parts.append(
            f"Paid APIs active: {_esc(', '.join(active))}"
            if active
            else "Paid APIs active: None"
        )

    credits = summary.get("credits_spent_this_run")
    if isinstance(credits, dict):
        spent = [f"{k.title()} {v}" for k, v in credits.items() if v]
        if spent:
            parts.append(f"Credits reserved: {_esc(', '.join(spent))}")

    jd_found = _parse_int(summary.get("jd_contacts_found"), None)
    if jd_found is not None:
        jd_emails = _parse_int(summary.get("jd_direct_emails"), 0) or 0
        parts.append(f"JD extraction: {jd_found} leads ({jd_emails} with email)")

    if not parts:
        return "<span>Self-contained offline report.</span>"
    return " ".join(f'<span class="footer-chip">{p}</span>' for p in parts)


def _format_timestamp(summary: dict[str, Any] | None) -> str:
    raw = summary.get("generated_at") if isinstance(summary, dict) else None
    dt: datetime | None = None
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            dt = None
    if dt is None:
        dt = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC")


def build_report_html(
    rows: list[dict[str, Any]] | None,
    summary: dict[str, Any] | None = None,
    title: str = DEFAULT_TITLE,
) -> str:
    """Build a self-contained, offline-ready, XSS-safe HTML outreach dashboard."""
    normalized = [_normalize_row(r) for r in (rows or []) if isinstance(r, dict)]
    job_mode = any("job_id" in r for r in normalized) or (
        not normalized and isinstance(summary, dict) and "job_statuses" in summary
    )
    if job_mode:
        annotate_queue(normalized)
        for r in normalized:
            r["is_actionable"] = r["queue"] == "verified" and r["primary_email_safe"]
        normalized.sort(key=lambda r: r.get("published_at", ""), reverse=True)
        normalized.sort(key=lambda r: list(QUEUES).index(r["queue"]))
    else:
        for r in normalized:
            r["queue"] = r["priority"]
        normalized.sort(key=lambda r: (-r["jobs_30d"], r["company_name"].lower(), r["domain"].lower()))

    # Charts and provider diagnostics measure distinct companies, never repeated openings.
    domains: dict[str, dict[str, Any]] = {}
    for r in normalized:
        if r["domain"] and r["domain"] not in domains:
            domains[r["domain"]] = r
    metrics = _compute_metrics(list(domains.values()) if job_mode else normalized, summary)
    generated_label = _format_timestamp(summary)
    report_title = _str(title) or DEFAULT_TITLE
    run = summary or {}
    mode = "Dry run" if run.get("dry_run") else "Live run" if "dry_run" in run else ""
    meta = {
        "job_mode": job_mode,
        "jobs_covered": len(normalized) if job_mode else metrics["jobs_covered"],
        "total_domains": len(domains),
        "queues": QUEUES if job_mode else {k: f"{v[0]} {v[1]}" for k, v in PRIORITY_META.items()},
        "fields": JOB_FIELDS if job_mode else CSV_FIELDS,
    }
    matches = {r["primary_email"].lower() for r in normalized
               if r.get("match_status") == "matched" and r["primary_email"]
               and r["queue"] not in {"research", "restricted"}}
    verified = {r["primary_email"].lower() for r in normalized if r["is_actionable"]}
    if job_mode:
        review_verified = {
            r["review_email"].lower() for r in normalized
            if r.get("queue") == "review_role"
            and r.get("review_email")
            and r.get("review_email_verified") == "verified"
        }
        conflict_jobs = sum(1 for r in normalized if r["headcount_source"].lower() == "conflict")
        intro = (f'{len(normalized):,} live jobs across {len(domains):,} domains. '
                 f'{len(matches):,} distinct target addresses, {len(verified):,} verified and unrestricted, '
                 f'{len(review_verified):,} verified in review (role unconfirmed).')
        if conflict_jobs:
            intro += f' {conflict_jobs:,} headcount-conflict rows.'
    else:
        intro = "Company contacts may cover multiple openings. Check the individual listing before outreach."

    tokens = {
        "TITLE": _esc(report_title),
        "HEADING": "Outreach by job" if job_mode else "Company contacts",
        "INTRO": intro,
        "GENERATED_AT": _esc(generated_label),
        "MODE": mode,
        "KPI_HTML": _render_kpis(metrics, job_rows_count=len(normalized) if job_mode else None),
        "DIAG_HTML": _render_diagnostics(metrics, summary),
        "CHARTS_HTML": _render_charts(metrics),
        "FOOTER_META": _render_footer_meta(summary),
        "DATA_JSON": _safe_json_for_script(normalized),
        "REPORT_META_JSON": _safe_json_for_script(meta),
        "CSS": (TEMPLATES / "style.css").read_text(encoding="utf-8"),
        "SCRIPT": (TEMPLATES / "directory.js").read_text(encoding="utf-8"),
    }
    template = (TEMPLATES / "index.html").read_text(encoding="utf-8")
    return _PLACEHOLDER_RE.sub(lambda m: tokens[m.group(1)], template)


def _load_csv(path: str) -> list[dict[str, str]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return [dict(row) for row in reader]


def _load_summary(path: str | None) -> dict[str, Any] | None:
    if not path:
        return None
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Build a self-contained HTML outreach dashboard from enrichment CSV/JSON."
    )
    p.add_argument("--csv", required=True, help="Per-job CSV or company cache CSV")
    p.add_argument("--summary", default=None, help="Optional path to enrichment summary JSON file")
    p.add_argument("--out", required=True, help="Output path for generated HTML report")
    p.add_argument("--title", default=DEFAULT_TITLE, help="Report title")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    rows = _load_csv(args.csv)
    summary = _load_summary(args.summary)
    html_doc = build_report_html(rows, summary=summary, title=args.title)
    out_dir = os.path.dirname(os.path.abspath(args.out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(html_doc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
