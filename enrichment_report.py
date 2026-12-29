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
from typing import Any
from urllib.parse import quote, urlparse

DEFAULT_TITLE = "Growth For Impact — Outreach Intelligence"

PRIORITY_ORDER = ("p0", "p1", "p2", "p3")
PRIORITY_META = {
    "p0": ("P0", "Ready to email", "Direct or JD email, verified or MX valid"),
    "p1": ("P1", "Connect on LinkedIn", "Named person with /in/ profile, no direct email"),
    "p2": ("P2", "Generic inbox", "Valid role inbox such as careers@ or hr@"),
    "p3": ("P3", "Needs research", "Unverified, invalid, or missing actionable lead"),
}

CONFIDENCE_ORDER = ("high", "medium", "low", "none")
CONFIDENCE_LABELS = {
    "high": "High",
    "medium": "Medium",
    "low": "Low",
    "none": "None",
}

SIZE_ORDER = ("startup_lt30", "mid_30_300", "enterprise_gt300", "unknown")
SIZE_LABELS = {
    "startup_lt30": "<30 Founders",
    "mid_30_300": "30–300 Mid",
    "enterprise_gt300": ">300 Enterprise",
    "unknown": "Unknown",
}

SOURCE_ORDER = ("jd_consensus", "site_crawl", "apollo", "hunter", "snov", "wikidata", "none")
SOURCE_LABELS = {
    "jd_consensus": "JD Consensus",
    "site_crawl": "Site Crawl",
    "apollo": "Apollo",
    "hunter": "Hunter",
    "snov": "Snov",
    "wikidata": "Wikidata",
    "none": "None",
    "other": "Other",
}

_SOURCE_ALIASES = {
    "jd_consensus": "jd_consensus",
    "jd_direct": "jd_consensus",
    "jd": "jd_consensus",
    "job_description": "jd_consensus",
    "site_crawl": "site_crawl",
    "company_site": "site_crawl",
    "site": "site_crawl",
    "website": "site_crawl",
    "jsonld": "site_crawl",
    "apollo": "apollo",
    "hunter": "hunter",
    "snov": "snov",
    "snov_io": "snov",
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
    if isinstance(value, float):
        return int(value) if value == value else default
    text = str(value).strip().replace(",", "")
    if not text:
        return default
    try:
        return int(float(text))
    except ValueError:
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
    url = _str(raw)
    if not url:
        return ""
    if any(ch in url for ch in ("\r", "\n", "\t", "\x00")):
        return ""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return ""
    if not parsed.netloc:
        return ""
    return url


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
        if employee_count < 30:
            return "startup_lt30"
        if employee_count <= 300:
            return "mid_30_300"
        return "enterprise_gt300"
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
    if is_direct_email and is_verified_or_mx:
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

    is_direct_email = bool(primary_email) and primary_email_type not in {"none", "general_inbox"}
    is_linkedin_only = (not primary_email) and bool(primary_li)
    is_actionable = bool(primary_email) or bool(primary_li)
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

    return {
        "domain": domain,
        "company_name": company_name,
        "company_website": company_website,
        "jobs_30d": jobs_30d,
        "employee_count": emp_count,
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

    return {
        "total_domains": total_domains,
        "jobs_covered": jobs_covered,
        "live_jobs_summary": live_jobs_summary,
        "skipped_no_domain": skipped_no_domain,
        "skipped_fresh": skipped_fresh,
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


def _render_priority_queue(metrics: dict[str, Any]) -> str:
    total = metrics["total_domains"]
    cls_map = {
        "p0": ("prio-p0", "fill-emerald"),
        "p1": ("prio-p1", "fill-teal"),
        "p2": ("prio-p2", "fill-ochre"),
        "p3": ("prio-p3", "fill-muted"),
    }
    cards: list[str] = []
    for key in PRIORITY_ORDER:
        code, label, desc = PRIORITY_META[key]
        cnt = metrics["priority_counts"][key]
        pct_val = _pct_num(cnt, total)
        card_cls, bar_cls = cls_map[key]
        cards.append(
            f'<button type="button" class="prio-card {card_cls}" data-priority-target="{key}" '
            f'aria-pressed="false" title="Filter to {_esc(code)} {_esc(label)}">'
            f'<div class="prio-top">'
            f'<span class="prio-pill {card_cls}">{_esc(code)}</span>'
            f'<span class="prio-share">{_pct(cnt, total)}</span>'
            f"</div>"
            f'<div class="prio-count-row">'
            f'<span class="prio-count">{cnt:,}</span>'
            f'<span class="prio-name">{_esc(label)}</span>'
            f"</div>"
            f'<div class="prio-desc">{_esc(desc)}</div>'
            f'<span class="prio-track" aria-hidden="true">'
            f'<span class="prio-fill {bar_cls}" style="width:{pct_val:.1f}%"></span>'
            f"</span>"
            f"</button>"
        )
    return (
        '<section class="prio-strip" aria-label="Outreach priority queue">'
        '<div class="prio-head">'
        '<h2 class="panel-title">Outreach priority queue</h2>'
        '<span class="panel-meta">Click a tier to filter the directory</span>'
        "</div>"
        f'<div class="prio-grid">{"".join(cards)}</div>'
        "</section>"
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
        "apollo": "fill-slate",
        "hunter": "fill-moss",
        "snov": "fill-ochre",
        "wikidata": "fill-plum",
        "none": "fill-muted",
        "other": "fill-slate-soft",
    }
    src_keys = [k for k in SOURCE_ORDER if k != "wikidata" or metrics["source_counts"].get("wikidata", 0) > 0]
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

    health_cells = [
        ("Missing headcount", f"{metrics['missing_headcount']:,}", _pct(metrics["missing_headcount"], total), metrics["missing_headcount"] > 0),
        ("Domains with errors", f"{metrics['error_domains']:,}", _pct(metrics["error_domains"], total), metrics["error_domains"] > 0),
        ("MX valid domains", f"{metrics['domains_mx_valid']:,}", _pct(metrics["domains_mx_valid"], total), False),
    ]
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


def _render_kpis(metrics: dict[str, Any]) -> str:
    total = metrics["total_domains"]
    jobs_sub = "covered by report rows"
    if metrics["live_jobs_summary"] is not None:
        if metrics["live_jobs_summary"] != metrics["jobs_covered"] or metrics["skipped_no_domain"]:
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
        ("Live jobs covered", f"{metrics['jobs_covered']:,}", jobs_sub, False),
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
            else "Paid APIs active: None (free-tier crawl, Wikidata, and JD consensus)"
        )

    credits = summary.get("credits_spent_this_run")
    if isinstance(credits, dict):
        spent = [f"{k.title()} {v}" for k, v in credits.items() if v]
        if spent:
            parts.append(f"Credits spent: {_esc(', '.join(spent))}")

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
    normalized.sort(key=lambda r: (-r["jobs_30d"], r["company_name"].lower(), r["domain"].lower()))

    metrics = _compute_metrics(normalized, summary)
    report_title = _str(title) or DEFAULT_TITLE
    generated_label = _format_timestamp(summary)

    is_dry_run = bool(summary.get("dry_run")) if isinstance(summary, dict) and "dry_run" in summary else None
    mode_badge = ""
    if is_dry_run is True:
        mode_badge = '<span class="mode-badge mode-dry">Dry run</span>'
    elif is_dry_run is False:
        mode_badge = '<span class="mode-badge mode-live">Live run</span>'

    lookback_days = _parse_int(summary.get("days"), None) if isinstance(summary, dict) else None
    lookback_html = f'<span class="meta-item">Window: {lookback_days} days</span>' if lookback_days else ""

    fallback_rows = ""
    if not normalized:
        fallback_rows = '<p class="empty-noscript">No company rows were included in this report.</p>'

    tokens = {
        "TITLE": _esc(report_title),
        "GENERATED_AT": _esc(generated_label),
        "LOOKBACK_HTML": lookback_html,
        "MODE_BADGE": mode_badge,
        "KPI_HTML": _render_kpis(metrics),
        "PRIORITY_HTML": _render_priority_queue(metrics),
        "CHARTS_HTML": _render_charts(metrics),
        "DIAG_HTML": _render_diagnostics(metrics, summary),
        "FALLBACK_HTML": fallback_rows,
        "FOOTER_META": _render_footer_meta(summary),
        "TOTAL_COUNT": str(metrics["total_domains"]),
        "DATA_JSON": _safe_json_for_script(normalized),
        "REPORT_META_JSON": _safe_json_for_script(
            {
                "title": report_title,
                "generated_at": generated_label,
                "total_domains": metrics["total_domains"],
                "jobs_covered": metrics["jobs_covered"],
            }
        ),
    }

    return _PLACEHOLDER_RE.sub(lambda m: tokens.get(m.group(1), m.group(0)), _HTML_TEMPLATE)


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
    p.add_argument("--csv", required=True, help="Path to enrichment company_contacts CSV file")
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


_HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>__TITLE__</title>
<style>
  :root {
    --canvas: #f7f8f6;
    --surface: #ffffff;
    --surface-subtle: #eff2ee;
    --surface-hover: #f4f7f3;
    --ink: #111c18;
    --ink-muted: #4b5b54;
    --ink-subtle: #596a62;
    --border: #dbe1dc;
    --border-strong: #bfcac1;
    --accent: #0e6b4e;
    --accent-hover: #0a553e;
    --accent-soft: #e4f1eb;
    --teal: #245d6d;
    --teal-soft: #e6f0f3;
    --slate: #435769;
    --slate-soft: #ebeff3;
    --moss: #487344;
    --plum: #5d516e;
    --ochre: #8c5710;
    --ochre-soft: #f7eee0;
    --brick: #962f26;
    --brick-soft: #f8e8e6;
    --muted-bar: #c4cdc7;
    --pill-active-bg: #111c18;
    --pill-active-fg: #f7f8f6;
    --backdrop: rgba(17, 28, 24, 0.44);
    --font-sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    --font-serif: ui-serif, "Iowan Old Style", "Palatino Linotype", "Book Antiqua", Georgia, serif;
    --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --radius-sm: 6px;
    --radius-md: 10px;
  }

  @media (prefers-color-scheme: dark) {
    :root {
      --canvas: #0e1412;
      --surface: #141c19;
      --surface-subtle: #1b2521;
      --surface-hover: #18221e;
      --ink: #eaf0ec;
      --ink-muted: #a6b7ae;
      --ink-subtle: #8d9f96;
      --border: #25332d;
      --border-strong: #374a42;
      --accent: #39bc8c;
      --accent-hover: #53cb9f;
      --accent-soft: #163329;
      --teal: #5eaac0;
      --teal-soft: #162a31;
      --slate: #89a0b4;
      --slate-soft: #1b252d;
      --moss: #79b174;
      --plum: #a495bb;
      --ochre: #d89b46;
      --ochre-soft: #2c2315;
      --brick: #df776e;
      --brick-soft: #311d1b;
      --muted-bar: #415049;
      --pill-active-bg: #eaf0ec;
      --pill-active-fg: #0e1412;
      --backdrop: rgba(0, 0, 0, 0.64);
    }
  }

  *, *::before, *::after {
    box-sizing: border-box;
  }

  html {
    background: var(--canvas);
    color: var(--ink);
    font-family: var(--font-sans);
    font-size: 14px;
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
  }

  body {
    margin: 0;
    padding: 0 0 48px;
  }

  body.modal-open {
    overflow: hidden;
  }

  a {
    color: var(--accent);
    text-decoration: none;
  }

  a:hover {
    text-decoration: underline;
    color: var(--accent-hover);
  }

  button {
    font-family: inherit;
    font-size: inherit;
    color: inherit;
  }

  :focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }

  .shell {
    max-width: 1400px;
    margin: 0 auto;
    padding: 0 24px;
  }

  /* Header */
  .report-header {
    border-bottom: 1px solid var(--border);
    background: var(--surface);
    padding: 20px 0;
    margin-bottom: 22px;
  }

  .header-inner {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 20px;
    flex-wrap: wrap;
  }

  .brand-row {
    display: flex;
    align-items: center;
    gap: 14px;
    min-width: 0;
  }

  .brand-mark {
    width: 34px;
    height: 34px;
    flex-shrink: 0;
    border-radius: 8px;
    background: var(--accent-soft);
    color: var(--accent);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border: 1px solid color-mix(in srgb, var(--accent) 22%, transparent);
  }

  .title-block {
    min-width: 0;
  }

  .report-title {
    margin: 0;
    font-family: var(--font-serif);
    font-size: 1.75rem;
    font-weight: 600;
    line-height: 1.18;
    letter-spacing: -0.02em;
    color: var(--ink);
  }

  .meta-line {
    margin-top: 4px;
    display: flex;
    align-items: center;
    gap: 14px;
    flex-wrap: wrap;
    font-size: 0.857rem;
    color: var(--ink-subtle);
    font-variant-numeric: tabular-nums;
  }

  .meta-item {
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }

  .header-actions {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
    padding-top: 4px;
  }

  .mode-badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 0.786rem;
    font-weight: 600;
    border: 1px solid transparent;
  }

  .mode-badge::before {
    content: "";
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: currentColor;
  }

  .mode-dry {
    background: var(--ochre-soft);
    color: var(--ochre);
    border-color: color-mix(in srgb, var(--ochre) 28%, transparent);
  }

  .mode-live {
    background: var(--accent-soft);
    color: var(--accent);
    border-color: color-mix(in srgb, var(--accent) 28%, transparent);
  }

  .btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    padding: 7px 12px;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink);
    font-size: 0.857rem;
    font-weight: 500;
    cursor: pointer;
    transition: background 120ms ease, border-color 120ms ease;
    white-space: nowrap;
  }

  .btn:hover {
    background: var(--surface-subtle);
    border-color: var(--border-strong);
    text-decoration: none;
  }

  .btn-primary {
    background: var(--accent);
    border-color: var(--accent);
    color: #ffffff;
  }

  .btn-primary:hover {
    background: var(--accent-hover);
    border-color: var(--accent-hover);
    color: #ffffff;
  }

  .btn-disabled,
  .btn[aria-disabled="true"] {
    opacity: 0.45;
    pointer-events: none;
  }

  @media (prefers-color-scheme: dark) {
    .btn-primary,
    .btn-primary:hover {
      color: #08120e;
    }
  }

  /* KPI Ledger */
  .kpi-strip {
    display: grid;
    grid-template-columns: repeat(6, minmax(0, 1fr));
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    overflow: hidden;
    margin-bottom: 18px;
  }

  .kpi-cell {
    padding: 16px 18px;
    border-right: 1px solid var(--border);
    min-width: 0;
  }

  .kpi-cell:last-child {
    border-right: none;
  }

  .kpi-accent {
    background: color-mix(in srgb, var(--accent-soft) 55%, var(--surface));
  }

  .kpi-label {
    font-size: 0.8rem;
    color: var(--ink-muted);
    font-weight: 500;
    margin-bottom: 6px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .kpi-value {
    font-size: 1.7rem;
    font-weight: 600;
    letter-spacing: -0.025em;
    line-height: 1.1;
    color: var(--ink);
    font-variant-numeric: tabular-nums;
  }

  .kpi-accent .kpi-value {
    color: var(--accent);
  }

  .kpi-sub {
    margin-top: 6px;
    font-size: 0.786rem;
    color: var(--ink-subtle);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* Priority Queue */
  .prio-strip {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 15px 18px 17px;
    margin-bottom: 18px;
  }

  .prio-head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 12px;
    flex-wrap: wrap;
  }

  .prio-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 12px;
  }

  .prio-card {
    text-align: left;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--canvas);
    padding: 12px 14px 10px;
    cursor: pointer;
    display: flex;
    flex-direction: column;
    gap: 6px;
    transition: background 120ms ease, border-color 120ms ease;
    min-width: 0;
  }

  .prio-card:hover {
    background: var(--surface-subtle);
    border-color: var(--border-strong);
  }

  .prio-card[aria-pressed="true"] {
    background: var(--surface);
    border-color: var(--ink);
    box-shadow: inset 0 0 0 1px var(--ink);
  }

  .prio-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }

  .prio-pill {
    display: inline-flex;
    align-items: center;
    padding: 1px 7px;
    border-radius: 999px;
    font-size: 0.73rem;
    font-weight: 700;
    letter-spacing: 0.02em;
    border: 1px solid transparent;
    white-space: nowrap;
  }

  .prio-pill.prio-p0 {
    background: var(--accent-soft);
    color: var(--accent);
    border-color: color-mix(in srgb, var(--accent) 26%, transparent);
  }

  .prio-pill.prio-p1 {
    background: var(--teal-soft);
    color: var(--teal);
    border-color: color-mix(in srgb, var(--teal) 26%, transparent);
  }

  .prio-pill.prio-p2 {
    background: var(--ochre-soft);
    color: var(--ochre);
    border-color: color-mix(in srgb, var(--ochre) 28%, transparent);
  }

  .prio-pill.prio-p3 {
    background: var(--surface-subtle);
    color: var(--ink-subtle);
    border-color: var(--border);
  }

  .prio-share {
    font-size: 0.786rem;
    color: var(--ink-subtle);
    font-variant-numeric: tabular-nums;
  }

  .prio-count-row {
    display: flex;
    align-items: baseline;
    gap: 8px;
    min-width: 0;
  }

  .prio-count {
    font-size: 1.4rem;
    font-weight: 600;
    line-height: 1.1;
    color: var(--ink);
    font-variant-numeric: tabular-nums;
  }

  .prio-name {
    font-size: 0.857rem;
    font-weight: 600;
    color: var(--ink);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .prio-desc {
    font-size: 0.76rem;
    color: var(--ink-subtle);
    line-height: 1.35;
    flex: 1;
  }

  .prio-track {
    display: block;
    width: 100%;
    height: 4px;
    border-radius: 999px;
    background: var(--surface-subtle);
    overflow: hidden;
    margin-top: 2px;
  }

  .prio-fill {
    display: block;
    height: 100%;
    border-radius: 999px;
  }

  /* Analytical Charts & Diagnostics */
  .charts-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 16px;
    margin-bottom: 18px;
  }

  .diag-grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1.35fr);
    gap: 16px;
    margin-bottom: 22px;
  }

  .panel {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 16px 18px;
    min-width: 0;
  }

  .panel-head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 12px;
  }

  .panel-title {
    margin: 0;
    font-size: 0.928rem;
    font-weight: 600;
    color: var(--ink);
  }

  .panel-meta {
    font-size: 0.786rem;
    color: var(--ink-subtle);
    font-variant-numeric: tabular-nums;
  }

  .seg-bar {
    display: block;
    width: 100%;
    height: 12px;
    margin-bottom: 14px;
  }

  .seg-empty {
    fill: var(--surface-subtle);
  }

  .fill-emerald { fill: var(--accent); background: var(--accent); }
  .fill-teal { fill: var(--teal); background: var(--teal); }
  .fill-slate { fill: var(--slate); background: var(--slate); }
  .fill-moss { fill: var(--moss); background: var(--moss); }
  .fill-plum { fill: var(--plum); background: var(--plum); }
  .fill-ochre { fill: var(--ochre); background: var(--ochre); }
  .fill-muted { fill: var(--muted-bar); background: var(--muted-bar); }
  .fill-slate-soft { fill: var(--ink-subtle); background: var(--ink-subtle); }

  .legend-list,
  .source-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    gap: 7px;
  }

  .legend-list {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    column-gap: 18px;
  }

  .legend-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    font-size: 0.857rem;
  }

  .legend-key {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    color: var(--ink-muted);
    min-width: 0;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .swatch {
    width: 8px;
    height: 8px;
    border-radius: 2px;
    flex-shrink: 0;
  }

  .legend-val {
    font-variant-numeric: tabular-nums;
    font-weight: 600;
    color: var(--ink);
    white-space: nowrap;
  }

  .legend-pct {
    margin-left: 5px;
    font-weight: 400;
    color: var(--ink-subtle);
    font-size: 0.786rem;
    display: inline-block;
    min-width: 30px;
    text-align: right;
  }

  .source-row {
    display: grid;
    grid-template-columns: 96px minmax(48px, 1fr) 68px;
    align-items: center;
    gap: 10px;
    font-size: 0.83rem;
  }

  .mx-row {
    grid-template-columns: 122px minmax(48px, 1fr) 68px;
  }

  .source-label {
    color: var(--ink-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .mini-bar {
    width: 100%;
    height: 7px;
    display: block;
  }

  .source-row .legend-val {
    text-align: right;
  }

  .diag-empty {
    margin: 6px 0 0;
    font-size: 0.84rem;
    color: var(--ink-subtle);
  }

  .health-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(135px, 1fr));
    gap: 10px;
  }

  .health-stat {
    background: var(--canvas);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 10px 12px;
    min-width: 0;
  }

  .health-label {
    font-size: 0.76rem;
    color: var(--ink-subtle);
    margin-bottom: 4px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .health-val {
    font-size: 1.15rem;
    font-weight: 600;
    color: var(--ink);
    font-variant-numeric: tabular-nums;
  }

  .health-val.is-warn {
    color: var(--ochre);
  }

  .health-pct {
    font-size: 0.76rem;
    font-weight: 400;
    color: var(--ink-subtle);
  }

  .hc-row {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
    margin-top: 10px;
  }

  .hc-chip {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.75rem;
    color: var(--ink-muted);
    background: var(--surface-subtle);
    border: 1px solid var(--border);
    font-variant-numeric: tabular-nums;
  }

  .hc-chip strong {
    color: var(--ink);
    font-weight: 600;
  }

  .prov-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
    gap: 8px;
    margin-top: 10px;
    padding-top: 10px;
    border-top: 1px solid var(--border);
  }

  .prov-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    font-size: 0.78rem;
    background: var(--canvas);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 6px 10px;
    min-width: 0;
  }

  .prov-name {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-weight: 600;
    color: var(--ink);
  }

  .prov-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    flex-shrink: 0;
  }

  .dot-on { background: var(--accent); }
  .dot-off { background: var(--muted-bar); }

  .prov-detail {
    color: var(--ink-subtle);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* Directory Section */
  .directory {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    overflow: hidden;
  }

  .toolbar {
    padding: 14px 18px;
    border-bottom: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .toolbar-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }

  .search-wrap {
    position: relative;
    flex: 1 1 280px;
    max-width: 460px;
  }

  .search-icon {
    position: absolute;
    left: 11px;
    top: 50%;
    transform: translateY(-50%);
    color: var(--ink-subtle);
    pointer-events: none;
  }

  .search-input {
    width: 100%;
    height: 36px;
    padding: 0 34px 0 34px;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--canvas);
    color: var(--ink);
    font-family: inherit;
    font-size: 0.893rem;
    transition: border-color 120ms ease, background 120ms ease;
  }

  .search-input::placeholder {
    color: var(--ink-subtle);
  }

  .search-input:focus {
    outline: none;
    border-color: var(--accent);
    background: var(--surface);
  }

  .search-clear {
    position: absolute;
    right: 6px;
    top: 50%;
    transform: translateY(-50%);
    border: none;
    background: transparent;
    color: var(--ink-subtle);
    width: 24px;
    height: 24px;
    border-radius: 4px;
    cursor: pointer;
    display: none;
    align-items: center;
    justify-content: center;
  }

  .search-clear:hover {
    background: var(--surface-subtle);
    color: var(--ink);
  }

  .search-wrap.has-value .search-clear {
    display: inline-flex;
  }

  .toolbar-right {
    display: flex;
    align-items: center;
    gap: 14px;
    flex-wrap: wrap;
  }

  .kbd-hints {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    font-size: 0.76rem;
    color: var(--ink-subtle);
    flex-wrap: wrap;
  }

  .kbd-group {
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }

  kbd {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-width: 18px;
    height: 18px;
    padding: 0 4px;
    font-family: var(--font-mono);
    font-size: 0.7rem;
    line-height: 1;
    color: var(--ink-muted);
    background: var(--canvas);
    border: 1px solid var(--border-strong);
    border-radius: 4px;
  }

  .result-count {
    font-size: 0.857rem;
    color: var(--ink-muted);
    font-variant-numeric: tabular-nums;
  }

  .pills {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }

  .pill-sep {
    width: 1px;
    height: 18px;
    background: var(--border);
    margin: 0 3px;
  }

  .pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 11px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink-muted);
    font-size: 0.81rem;
    font-weight: 500;
    cursor: pointer;
    transition: background 110ms ease, color 110ms ease, border-color 110ms ease;
    white-space: nowrap;
  }

  .pill:hover {
    background: var(--surface-subtle);
    color: var(--ink);
    border-color: var(--border-strong);
  }

  .pill[aria-pressed="true"] {
    background: var(--pill-active-bg);
    border-color: var(--pill-active-bg);
    color: var(--pill-active-fg);
  }

  .pill-count {
    font-variant-numeric: tabular-nums;
    font-size: 0.74rem;
    opacity: 0.78;
  }

  /* Table */
  .table-scroll {
    width: 100%;
    overflow-x: auto;
  }

  table {
    width: 100%;
    border-collapse: collapse;
    min-width: 1080px;
  }

  thead th {
    background: var(--surface-subtle);
    border-bottom: 1px solid var(--border);
    text-align: left;
    font-size: 0.786rem;
    font-weight: 600;
    color: var(--ink-muted);
    padding: 0;
    white-space: nowrap;
    position: sticky;
    top: 0;
    z-index: 2;
  }

  .th-plain {
    padding: 10px 12px;
  }

  .sort-btn {
    width: 100%;
    display: inline-flex;
    align-items: center;
    justify-content: flex-start;
    gap: 5px;
    padding: 10px 12px;
    border: none;
    background: transparent;
    color: inherit;
    font-weight: 600;
    font-size: inherit;
    cursor: pointer;
    white-space: nowrap;
  }

  .sort-btn:hover {
    color: var(--ink);
  }

  .sort-btn.num {
    justify-content: flex-end;
  }

  .sort-ind {
    width: 12px;
    height: 12px;
    opacity: 0.35;
    flex-shrink: 0;
    transition: opacity 110ms ease, transform 110ms ease;
  }

  th[aria-sort="ascending"] .sort-ind,
  th[aria-sort="descending"] .sort-ind {
    opacity: 1;
    color: var(--accent);
  }

  th[aria-sort="ascending"] .sort-ind {
    transform: rotate(180deg);
  }

  tbody tr.data-row {
    border-bottom: 1px solid var(--border);
    cursor: pointer;
    transition: background 100ms ease;
  }

  tbody tr.data-row:hover {
    background: var(--surface-hover);
  }

  tbody tr.data-row.row-focused {
    background: var(--surface-hover);
    box-shadow: inset 3px 0 0 var(--accent);
  }

  tbody tr.data-row[data-expanded="true"] {
    background: var(--surface-hover);
    border-bottom-color: transparent;
  }

  tbody td {
    padding: 11px 11px;
    vertical-align: top;
    font-size: 0.87rem;
  }

  td.num-cell {
    text-align: right;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }

  .company-name {
    font-weight: 600;
    color: var(--ink);
    line-height: 1.3;
    max-width: 240px;
    overflow-wrap: anywhere;
  }

  .company-sub {
    margin-top: 2px;
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    font-size: 0.786rem;
    color: var(--ink-subtle);
  }

  .ext-link {
    display: inline-flex;
    align-items: center;
    gap: 3px;
    color: var(--accent);
    font-weight: 500;
  }

  .jobs-num {
    font-weight: 600;
    color: var(--ink);
  }

  .emp-main {
    font-weight: 500;
    color: var(--ink);
  }

  .sub-meta {
    margin-top: 2px;
    font-size: 0.75rem;
    color: var(--ink-subtle);
  }

  .contact-name {
    font-weight: 600;
    color: var(--ink);
    line-height: 1.3;
  }

  .contact-title {
    margin-top: 2px;
    font-size: 0.79rem;
    color: var(--ink-muted);
    max-width: 220px;
  }

  .role-tag {
    display: inline-block;
    margin-top: 4px;
    font-size: 0.72rem;
    font-weight: 500;
    padding: 1px 6px;
    border-radius: 4px;
    background: var(--surface-subtle);
    color: var(--ink-muted);
  }

  .email-row {
    display: flex;
    align-items: center;
    gap: 5px;
    flex-wrap: nowrap;
  }

  .email-addr {
    font-weight: 500;
    color: var(--ink);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    max-width: 250px;
  }

  .row-action-btn {
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
    gap: 3px;
    padding: 3px 7px;
    border-radius: 5px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink-muted);
    font-size: 0.73rem;
    font-weight: 500;
    cursor: pointer;
    transition: background 110ms ease, color 110ms ease, border-color 110ms ease;
  }

  .row-action-btn:hover {
    background: var(--accent-soft);
    border-color: color-mix(in srgb, var(--accent) 35%, transparent);
    color: var(--accent);
  }

  .draft-btn {
    color: var(--accent);
    border-color: color-mix(in srgb, var(--accent) 28%, transparent);
    background: color-mix(in srgb, var(--accent-soft) 50%, var(--surface));
  }

  .status-row {
    margin-top: 4px;
    display: flex;
    align-items: center;
    gap: 5px;
    flex-wrap: wrap;
  }

  .badge {
    display: inline-flex;
    align-items: center;
    padding: 2px 7px;
    border-radius: 999px;
    font-size: 0.72rem;
    font-weight: 600;
    white-space: nowrap;
    border: 1px solid transparent;
  }

  .b-high, .b-verified {
    background: var(--accent-soft);
    color: var(--accent);
    border-color: color-mix(in srgb, var(--accent) 22%, transparent);
  }

  .b-medium, .b-mx {
    background: var(--teal-soft);
    color: var(--teal);
    border-color: color-mix(in srgb, var(--teal) 22%, transparent);
  }

  .b-low, .b-warn {
    background: var(--ochre-soft);
    color: var(--ochre);
    border-color: color-mix(in srgb, var(--ochre) 24%, transparent);
  }

  .b-err {
    background: var(--brick-soft);
    color: var(--brick);
    border-color: color-mix(in srgb, var(--brick) 24%, transparent);
  }

  .b-none {
    background: var(--surface-subtle);
    color: var(--ink-subtle);
    border-color: var(--border);
  }

  .muted-dash {
    color: var(--ink-subtle);
  }

  .source-text {
    font-size: 0.81rem;
    color: var(--ink-muted);
    white-space: nowrap;
  }

  .err-dot {
    display: inline-block;
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--brick);
    margin-left: 5px;
    vertical-align: middle;
  }

  .expand-cell {
    width: 38px;
    text-align: center;
    vertical-align: middle;
  }

  .expand-btn {
    width: 28px;
    height: 28px;
    border-radius: 6px;
    border: 1px solid transparent;
    background: transparent;
    color: var(--ink-subtle);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    transition: background 110ms ease, color 110ms ease, transform 150ms ease;
  }

  .expand-btn:hover {
    background: var(--surface-subtle);
    color: var(--ink);
  }

  .expand-btn[aria-expanded="true"] {
    color: var(--accent);
    transform: rotate(180deg);
  }

  /* Expanded Drawer */
  tr.drawer-row {
    border-bottom: 1px solid var(--border);
    background: var(--surface-subtle);
  }

  tr.drawer-row td {
    padding: 0;
  }

  .drawer-inner {
    padding: 16px 20px 18px;
    display: grid;
    grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr) minmax(0, 0.95fr);
    gap: 20px;
    border-top: 1px dashed var(--border-strong);
  }

  .drawer-section h3 {
    margin: 0 0 8px;
    font-size: 0.786rem;
    font-weight: 600;
    color: var(--ink-muted);
  }

  .alt-list {
    display: grid;
    gap: 8px;
  }

  .alt-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 9px 11px;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  .alt-top {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
  }

  .alt-name {
    font-weight: 600;
    color: var(--ink);
    font-size: 0.85rem;
  }

  .alt-title {
    font-size: 0.79rem;
    color: var(--ink-muted);
  }

  .alt-meta {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    font-size: 0.79rem;
  }

  .kv-grid {
    display: grid;
    grid-template-columns: max-content minmax(0, 1fr);
    column-gap: 14px;
    row-gap: 6px;
    margin: 0;
    font-size: 0.825rem;
  }

  .kv-grid dt {
    color: var(--ink-subtle);
    font-weight: 500;
  }

  .kv-grid dd {
    margin: 0;
    color: var(--ink);
    word-break: break-word;
  }

  .notes-box {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 10px 12px;
    font-size: 0.825rem;
    color: var(--ink-muted);
    line-height: 1.5;
    white-space: pre-wrap;
    word-break: break-word;
  }

  .error-box {
    margin-top: 8px;
    background: var(--brick-soft);
    border: 1px solid color-mix(in srgb, var(--brick) 28%, transparent);
    border-radius: var(--radius-sm);
    padding: 8px 11px;
    font-family: var(--font-mono);
    font-size: 0.76rem;
    color: var(--brick);
    word-break: break-word;
  }

  .empty-state {
    padding: 44px 20px;
    text-align: center;
    color: var(--ink-muted);
  }

  .empty-state p {
    margin: 0 0 12px;
  }

  .empty-noscript {
    padding: 20px;
    color: var(--ink-muted);
    text-align: center;
  }

  /* Draft Modal */
  .draft-backdrop {
    position: fixed;
    inset: 0;
    background: var(--backdrop);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 20px;
    z-index: 80;
  }

  .draft-backdrop[hidden] {
    display: none;
  }

  .draft-dialog {
    width: 100%;
    max-width: 600px;
    background: var(--surface);
    border: 1px solid var(--border-strong);
    border-radius: var(--radius-md);
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }

  .draft-head {
    padding: 14px 18px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }

  .draft-title {
    margin: 0;
    font-size: 1rem;
    font-weight: 600;
    color: var(--ink);
  }

  .modal-close {
    width: 30px;
    height: 30px;
    border: 1px solid transparent;
    border-radius: 6px;
    background: transparent;
    color: var(--ink-muted);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
  }

  .modal-close:hover {
    background: var(--surface-subtle);
    color: var(--ink);
  }

  .draft-body {
    padding: 16px 18px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .draft-recipient {
    background: var(--canvas);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 9px 12px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    font-size: 0.84rem;
  }

  .draft-to {
    display: flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
    word-break: break-all;
  }

  .draft-to-label {
    color: var(--ink-subtle);
    font-weight: 500;
  }

  .draft-badges {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }

  .field-label {
    display: block;
    font-size: 0.786rem;
    font-weight: 600;
    color: var(--ink-muted);
    margin-bottom: 5px;
  }

  .draft-input,
  .draft-textarea {
    width: 100%;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--canvas);
    color: var(--ink);
    font-family: inherit;
    font-size: 0.893rem;
    line-height: 1.5;
    padding: 8px 11px;
  }

  .draft-textarea {
    min-height: 150px;
    resize: vertical;
  }

  .draft-input:focus,
  .draft-textarea:focus {
    outline: none;
    border-color: var(--accent);
    background: var(--surface);
  }

  .draft-notice {
    font-size: 0.786rem;
    color: var(--ink-subtle);
    margin: 0;
  }

  .draft-warn {
    font-size: 0.79rem;
    color: var(--brick);
    background: var(--brick-soft);
    border: 1px solid color-mix(in srgb, var(--brick) 25%, transparent);
    border-radius: var(--radius-sm);
    padding: 7px 10px;
    margin: 0;
  }

  .draft-foot {
    padding: 12px 18px;
    border-top: 1px solid var(--border);
    background: var(--surface-subtle);
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 8px;
    flex-wrap: wrap;
  }

  /* Footer */
  .report-footer {
    margin-top: 20px;
    padding-top: 14px;
    border-top: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    font-size: 0.786rem;
    color: var(--ink-subtle);
  }

  .footer-items {
    display: flex;
    align-items: center;
    gap: 14px;
    flex-wrap: wrap;
  }

  .footer-chip {
    display: inline-flex;
    align-items: center;
  }

  /* Toast */
  .toast {
    position: fixed;
    right: 20px;
    bottom: 20px;
    padding: 10px 14px;
    border-radius: var(--radius-sm);
    background: var(--ink);
    color: var(--canvas);
    font-size: 0.857rem;
    font-weight: 500;
    opacity: 0;
    transform: translateY(8px);
    pointer-events: none;
    transition: opacity 150ms ease, transform 150ms ease;
    z-index: 90;
    max-width: 340px;
    word-break: break-word;
  }

  .toast.visible {
    opacity: 1;
    transform: translateY(0);
  }

  /* Responsive */
  @media (max-width: 1120px) {
    .kpi-strip {
      grid-template-columns: repeat(3, minmax(0, 1fr));
    }
    .kpi-cell {
      border-bottom: 1px solid var(--border);
    }
    .kpi-cell:nth-child(3n) {
      border-right: none;
    }
    .kpi-cell:nth-last-child(-n+3) {
      border-bottom: none;
    }
    .prio-grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .charts-grid,
    .diag-grid,
    .drawer-inner {
      grid-template-columns: 1fr;
    }
  }

  @media (max-width: 680px) {
    .shell {
      padding: 0 14px;
    }
    .report-title {
      font-size: 1.4rem;
    }
    .kpi-strip {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .kpi-cell:nth-child(3n) {
      border-right: 1px solid var(--border);
    }
    .kpi-cell:nth-child(2n) {
      border-right: none;
    }
    .kpi-cell:nth-last-child(-n+3) {
      border-bottom: 1px solid var(--border);
    }
    .kpi-cell:nth-last-child(-n+2) {
      border-bottom: none;
    }
    .prio-grid,
    .legend-list,
    .health-grid {
      grid-template-columns: 1fr;
    }
    .kbd-hints {
      display: none;
    }
  }

  @media print {
    :root {
      --canvas: #ffffff;
      --surface: #ffffff;
      --surface-subtle: #f4f5f4;
      --ink: #111c18;
      --ink-muted: #4b5b54;
      --ink-subtle: #596a62;
      --border: #d0d6d1;
    }
    body {
      padding: 0;
    }
    .header-actions,
    .toolbar,
    .row-action-btn,
    .expand-cell,
    .draft-backdrop,
    .toast {
      display: none !important;
    }
    .table-scroll {
      overflow: visible;
    }
    table {
      min-width: 0;
      font-size: 10px;
    }
    .report-header {
      margin-bottom: 14px;
      padding: 10px 0;
    }
    .prio-grid {
      grid-template-columns: repeat(4, 1fr);
    }
    .charts-grid {
      grid-template-columns: repeat(3, 1fr);
      gap: 10px;
    }
    .diag-grid {
      grid-template-columns: 1fr 1.35fr;
      gap: 10px;
    }
    .kpi-strip {
      grid-template-columns: repeat(6, 1fr);
    }
  }
</style>
</head>
<body>
<header class="report-header">
  <div class="shell header-inner">
    <div class="brand-row">
      <div class="brand-mark" aria-hidden="true">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
          <path d="M11 20A7 7 0 0 1 9.8 6.1C15.5 5 17 4.48 19 2c1 2 2 4.18 2 8 0 5.5-4.78 10-10 10Z"/>
          <path d="M2 21c0-3 1.85-5.36 5.08-6C9.5 14.52 12 13 13 12"/>
        </svg>
      </div>
      <div class="title-block">
        <h1 class="report-title">__TITLE__</h1>
        <div class="meta-line">
          <span class="meta-item">Generated __GENERATED_AT__</span>
          __LOOKBACK_HTML__
          <span class="meta-item">Offline snapshot</span>
        </div>
      </div>
    </div>
    <div class="header-actions">
      __MODE_BADGE__
      <button type="button" class="btn" id="btn-print">Print report</button>
      <button type="button" class="btn btn-primary" id="btn-export-top">Export filtered CSV</button>
    </div>
  </div>
</header>

<main class="shell">
  __KPI_HTML__
  __PRIORITY_HTML__
  __CHARTS_HTML__
  __DIAG_HTML__

  <section class="directory" aria-label="Company outreach directory">
    <div class="toolbar">
      <div class="toolbar-top">
        <div class="search-wrap" id="search-wrap">
          <svg class="search-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="11" cy="11" r="8"/>
            <path d="m21 21-4.3-4.3"/>
          </svg>
          <input type="search" id="search-input" class="search-input" placeholder="Search company, domain, name, title, email, or notes" aria-label="Search companies and contacts" autocomplete="off">
          <button type="button" class="search-clear" id="search-clear" aria-label="Clear search">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M18 6 6 18"/><path d="m6 6 12 12"/>
            </svg>
          </button>
        </div>
        <div class="toolbar-right">
          <div class="kbd-hints" aria-label="Keyboard shortcuts">
            <span class="kbd-group"><kbd>/</kbd><span>Search</span></span>
            <span class="kbd-group"><kbd>j</kbd><kbd>k</kbd><span>Move</span></span>
            <span class="kbd-group"><kbd>Enter</kbd><span>Details</span></span>
            <span class="kbd-group"><kbd>Esc</kbd><span>Close</span></span>
          </div>
          <span class="result-count" id="result-count">Showing __TOTAL_COUNT__ of __TOTAL_COUNT__ companies</span>
        </div>
      </div>
      <div class="pills" id="filter-pills" role="group" aria-label="Filter companies"></div>
    </div>

    <div class="table-scroll">
      <table>
        <thead>
          <tr>
            <th data-sort="priority" aria-sort="none">
              <button type="button" class="sort-btn" data-sort-key="priority">
                <span>Priority</span>
                <svg class="sort-ind" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
              </button>
            </th>
            <th data-sort="company" aria-sort="none">
              <button type="button" class="sort-btn" data-sort-key="company">
                <span>Company</span>
                <svg class="sort-ind" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
              </button>
            </th>
            <th data-sort="jobs_30d" aria-sort="descending">
              <button type="button" class="sort-btn num" data-sort-key="jobs_30d">
                <span>Jobs 30d</span>
                <svg class="sort-ind" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
              </button>
            </th>
            <th data-sort="employee_count" aria-sort="none">
              <button type="button" class="sort-btn num" data-sort-key="employee_count">
                <span>Employees</span>
                <svg class="sort-ind" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
              </button>
            </th>
            <th class="th-plain">Contact &amp; target</th>
            <th class="th-plain">Email &amp; status</th>
            <th class="th-plain">LinkedIn</th>
            <th class="th-plain">Source</th>
            <th data-sort="confidence" aria-sort="none">
              <button type="button" class="sort-btn" data-sort-key="confidence">
                <span>Confidence</span>
                <svg class="sort-ind" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
              </button>
            </th>
            <th class="th-plain expand-cell" aria-label="Details"></th>
          </tr>
        </thead>
        <tbody id="table-body"></tbody>
      </table>
      __FALLBACK_HTML__
      <div class="empty-state" id="empty-state" hidden>
        <p>No companies match your current search or filters.</p>
        <button type="button" class="btn" id="btn-reset">Reset filters</button>
      </div>
    </div>
  </section>

  <footer class="report-footer">
    <div class="footer-items">__FOOTER_META__</div>
    <span>No external scripts, fonts, or network calls.</span>
  </footer>
</main>

<div class="draft-backdrop" id="draft-modal" hidden>
  <div class="draft-dialog" role="dialog" aria-modal="true" aria-labelledby="draft-modal-title">
    <div class="draft-head">
      <h2 class="draft-title" id="draft-modal-title">Draft outreach email</h2>
      <button type="button" class="modal-close" id="draft-close" aria-label="Close draft dialog">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M18 6 6 18"/><path d="m6 6 12 12"/>
        </svg>
      </button>
    </div>
    <div class="draft-body">
      <div class="draft-recipient">
        <div class="draft-to">
          <span class="draft-to-label">To</span>
          <strong id="draft-to-email"></strong>
        </div>
        <div class="draft-badges" id="draft-badges"></div>
      </div>
      <div>
        <label class="field-label" for="draft-subject">Subject</label>
        <input type="text" id="draft-subject" class="draft-input" autocomplete="off">
      </div>
      <div>
        <label class="field-label" for="draft-text">Message</label>
        <textarea id="draft-text" class="draft-textarea"></textarea>
      </div>
      <p class="draft-warn" id="draft-invalid-warn" hidden>This address failed email safety validation. Review it manually before sending.</p>
      <p class="draft-notice">Review and personalize before sending. This helper never sends email automatically.</p>
    </div>
    <div class="draft-foot">
      <button type="button" class="btn" id="draft-cancel">Close</button>
      <button type="button" class="btn" id="draft-copy">Copy draft</button>
      <a class="btn btn-primary" id="draft-mailto" rel="noopener noreferrer">Open in mail client</a>
    </div>
  </div>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"></div>

<script type="application/json" id="report-data">__DATA_JSON__</script>
<script type="application/json" id="report-meta">__REPORT_META_JSON__</script>
<script>
(function () {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const rowsData = JSON.parse(document.getElementById("report-data").textContent || "[]");

  const CONF_RANK = { high: 4, medium: 3, low: 2, none: 1 };
  const PRIO_RANK = { p0: 1, p1: 2, p2: 3, p3: 4 };
  const PRIO_LABELS = {
    p0: { code: "P0", name: "Ready to email", cls: "prio-pill prio-p0" },
    p1: { code: "P1", name: "Connect on LinkedIn", cls: "prio-pill prio-p1" },
    p2: { code: "P2", name: "Generic inbox", cls: "prio-pill prio-p2" },
    p3: { code: "P3", name: "Needs research", cls: "prio-pill prio-p3" }
  };
  const SIZE_LABELS = {
    startup_lt30: "<30 Founders",
    mid_30_300: "30\u2013300 Mid",
    enterprise_gt300: ">300 Enterprise",
    unknown: "Unknown"
  };
  const ROLE_LABELS = {
    founder: "Target: Founder",
    hiring_manager_or_ta: "Target: Recruiter / TA",
    unknown: "Target: General"
  };
  const EMAIL_TYPE_LABELS = {
    founder_or_exec: "Founder / Exec",
    hiring_manager_jd: "Hiring Mgr (JD)",
    recruiting_hr: "Recruiting / HR",
    direct_named: "Direct named",
    general_inbox: "General inbox",
    none: "None"
  };
  const VERIFIED_LABELS = {
    verified: "Verified",
    mx_valid: "MX valid",
    unverified: "Unverified",
    invalid: "Invalid",
    unknown: "Unknown"
  };
  const CONF_LABELS = { high: "High", medium: "Medium", low: "Low", none: "None" };
  const SAFE_EMAIL_RE = /^[A-Za-z0-9._+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,63}$/;

  const FILTERS = [
    { id: "all", label: "All", test: () => true },
    { id: "p0", label: "P0 Ready", test: (r) => r.priority === "p0" },
    { id: "p1", label: "P1 LinkedIn", test: (r) => r.priority === "p1" },
    { id: "p2", label: "P2 Inbox", test: (r) => r.priority === "p2" },
    { id: "p3", label: "P3 Research", test: (r) => r.priority === "p3", sepAfter: true },
    { id: "startup", label: "<30 Startups", test: (r) => r.size_bucket === "startup_lt30" },
    { id: "midlarge", label: ">=30 Mid/Large", test: (r) => r.size_bucket === "mid_30_300" || r.size_bucket === "enterprise_gt300" },
    { id: "unknown_size", label: "Unknown Size", test: (r) => r.size_bucket === "unknown" },
    { id: "direct_email", label: "Direct Email", test: (r) => Boolean(r.is_direct_email) },
    { id: "linkedin_only", label: "LinkedIn Only", test: (r) => Boolean(r.is_linkedin_only) },
    { id: "high_conf", label: "High Confidence", test: (r) => r.confidence === "high" },
    { id: "needs_review", label: "Needs Review", test: (r) => Boolean(r.needs_review) }
  ];

  const state = {
    filter: "all",
    query: "",
    sortKey: "jobs_30d",
    sortDir: "desc",
    expanded: new Set(),
    filtered: rowsData.slice(),
    focusedIndex: -1,
    activeDraftRow: null,
    lastDraftTrigger: null
  };

  const els = {
    pills: document.getElementById("filter-pills"),
    prioCards: Array.from(document.querySelectorAll(".prio-card[data-priority-target]")),
    search: document.getElementById("search-input"),
    searchWrap: document.getElementById("search-wrap"),
    searchClear: document.getElementById("search-clear"),
    tbody: document.getElementById("table-body"),
    empty: document.getElementById("empty-state"),
    count: document.getElementById("result-count"),
    toast: document.getElementById("toast"),
    btnExportTop: document.getElementById("btn-export-top"),
    btnPrint: document.getElementById("btn-print"),
    btnReset: document.getElementById("btn-reset"),
    sortHeaders: Array.from(document.querySelectorAll("thead th[data-sort]")),
    draftModal: document.getElementById("draft-modal"),
    draftClose: document.getElementById("draft-close"),
    draftCancel: document.getElementById("draft-cancel"),
    draftCopy: document.getElementById("draft-copy"),
    draftMailto: document.getElementById("draft-mailto"),
    draftToEmail: document.getElementById("draft-to-email"),
    draftBadges: document.getElementById("draft-badges"),
    draftSubject: document.getElementById("draft-subject"),
    draftText: document.getElementById("draft-text"),
    draftInvalidWarn: document.getElementById("draft-invalid-warn")
  };

  let toastTimer = null;

  function showToast(message) {
    els.toast.textContent = message;
    els.toast.classList.add("visible");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      els.toast.classList.remove("visible");
    }, 2400);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgIcon(paths, size, strokeWidth) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("width", String(size || 13));
    svg.setAttribute("height", String(size || 13));
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", String(strokeWidth || 2));
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    for (const d of paths) {
      const p = document.createElementNS(SVG_NS, "path");
      p.setAttribute("d", d);
      svg.appendChild(p);
    }
    return svg;
  }

  function safeHttpUrl(raw) {
    if (!raw || typeof raw !== "string") return "";
    const trimmed = raw.trim();
    if (!/^https?:\/\//i.test(trimmed)) return "";
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
      if (!parsed.hostname) return "";
      return parsed.href;
    } catch (_) {
      return "";
    }
  }

  function isSafeEmail(raw) {
    if (!raw || typeof raw !== "string") return false;
    if (/[\r\n\x00]/.test(raw)) return false;
    const low = raw.toLowerCase();
    if (low.indexOf("%0a") !== -1 || low.indexOf("%0d") !== -1 || low.indexOf("%00") !== -1) return false;
    return SAFE_EMAIL_RE.test(raw.trim());
  }

  function buildMailtoUrl(email, subject, body) {
    if (!isSafeEmail(email)) return "";
    const cleanEmail = email.trim();
    const cleanSubject = String(subject || "").replace(/[\r\n\x00]+/g, " ").trim();
    const cleanBody = String(body || "").replace(/\x00/g, "");
    const parts = [];
    if (cleanSubject) parts.push("subject=" + encodeURIComponent(cleanSubject));
    if (cleanBody) parts.push("body=" + encodeURIComponent(cleanBody));
    return "mailto:" + cleanEmail + (parts.length ? "?" + parts.join("&") : "");
  }

  function externalLink(url, label, className) {
    const safe = safeHttpUrl(url);
    if (!safe) return null;
    const a = el("a", className || "ext-link", label);
    a.setAttribute("href", safe);
    a.setAttribute("target", "_blank");
    a.setAttribute("rel", "noopener noreferrer");
    return a;
  }

  function copyText(text, successMsg) {
    if (!text) return;
    const msg = successMsg || ("Copied " + text);
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).then(
        () => showToast(msg),
        () => fallbackCopy(text, msg)
      );
      return;
    }
    fallbackCopy(text, msg);
  }

  function fallbackCopy(text, successMsg) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      showToast(successMsg);
    } catch (_) {
      showToast("Copy unavailable in this browser");
    }
    document.body.removeChild(ta);
  }

  function firstNameOf(fullName) {
    const clean = String(fullName || "").trim();
    if (!clean) return "";
    const token = clean.split(/\s+/)[0];
    return token.replace(/[<>&"'`]/g, "");
  }

  function buildDraftTemplate(r) {
    const company = String(r.company_name || r.domain || "your team").trim();
    const count = Number(r.jobs_30d || 0);
    const rolePhrase = count === 1 ? "1 open role" : (count + " open roles");
    const first = firstNameOf(r.primary_name);
    const isFounder = r.size_bucket === "startup_lt30" || r.target_role === "founder";
    const isRecruiter = r.size_bucket === "mid_30_300" || r.size_bucket === "enterprise_gt300" || r.target_role === "hiring_manager_or_ta";
    const greeting = first ? ("Hi " + first + ",") : ("Hi " + company + " team,");

    if (isFounder) {
      return {
        subject: "Reaching climate candidates for " + company + "'s " + rolePhrase,
        body:
          greeting + "\n\n" +
          "We are featuring " + company + " on Growth For Impact across your " + rolePhrase + " from the last 30 days, and wanted to check who is best to connect with as we surface relevant sustainability talent.\n\n" +
          "Are you prioritizing any must-have skills or timelines for these hires? Happy to share a quick note on the candidates seeing your listings.\n\n" +
          "Best,"
      };
    }
    if (isRecruiter) {
      return {
        subject: "Visibility for " + company + "'s " + rolePhrase + " on Growth For Impact",
        body:
          greeting + "\n\n" +
          "Growth For Impact currently lists " + rolePhrase + " for " + company + " from the past 30 days for our sustainability and climate talent community.\n\n" +
          "If there is a priority role or updated hiring contact we should highlight for candidates, let me know and we will align our listing right away.\n\n" +
          "Best,"
      };
    }
    return {
      subject: company + " roles featured on Growth For Impact (" + rolePhrase + ")",
      body:
        greeting + "\n\n" +
        "We currently feature " + rolePhrase + " at " + company + " on Growth For Impact for climate and impact professionals.\n\n" +
        "Could you point me to the right hiring or talent lead if there are priority roles we should highlight?\n\n" +
        "Best,"
    };
  }

  function syncDraftMailto() {
    const r = state.activeDraftRow;
    if (!r) return;
    const href = buildMailtoUrl(r.primary_email, els.draftSubject.value, els.draftText.value);
    if (href) {
      els.draftMailto.setAttribute("href", href);
      els.draftMailto.removeAttribute("aria-disabled");
      els.draftMailto.classList.remove("btn-disabled");
      els.draftInvalidWarn.hidden = true;
    } else {
      els.draftMailto.removeAttribute("href");
      els.draftMailto.setAttribute("aria-disabled", "true");
      els.draftMailto.classList.add("btn-disabled");
      els.draftInvalidWarn.hidden = false;
    }
  }

  function openDraftModal(r, triggerBtn) {
    state.activeDraftRow = r;
    state.lastDraftTrigger = triggerBtn || null;
    const tpl = buildDraftTemplate(r);
    els.draftToEmail.textContent = r.primary_email || "";
    els.draftBadges.textContent = "";
    const pMeta = PRIO_LABELS[r.priority] || PRIO_LABELS.p3;
    els.draftBadges.appendChild(el("span", pMeta.cls, pMeta.code));
    els.draftBadges.appendChild(el("span", "badge b-none", SIZE_LABELS[r.size_bucket] || "Unknown"));
    els.draftSubject.value = tpl.subject;
    els.draftText.value = tpl.body;
    syncDraftMailto();
    els.draftModal.hidden = false;
    document.body.classList.add("modal-open");
    els.draftSubject.focus();
  }

  function closeDraftModal() {
    if (els.draftModal.hidden) return;
    els.draftModal.hidden = true;
    document.body.classList.remove("modal-open");
    const trigger = state.lastDraftTrigger;
    state.activeDraftRow = null;
    state.lastDraftTrigger = null;
    if (trigger && typeof trigger.focus === "function") {
      trigger.focus();
    }
  }

  function makeCopyButton(email) {
    const btn = el("button", "row-action-btn");
    btn.type = "button";
    btn.setAttribute("aria-label", "Copy " + email);
    btn.appendChild(svgIcon(["M8 8h12v12H8z", "M4 16H3a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1h12a1 1 0 0 1 1 1v1"], 11, 1.9));
    btn.appendChild(el("span", "", "Copy"));
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      copyText(email);
    });
    return btn;
  }

  function makeDraftButton(r) {
    const btn = el("button", "row-action-btn draft-btn");
    btn.type = "button";
    btn.setAttribute("aria-label", "Draft email to " + r.primary_email);
    btn.appendChild(el("span", "", "Draft"));
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openDraftModal(r, btn);
    });
    return btn;
  }

  function verifiedBadgeClass(status) {
    if (status === "verified") return "badge b-verified";
    if (status === "mx_valid") return "badge b-mx";
    if (status === "invalid") return "badge b-err";
    if (status === "unverified") return "badge b-warn";
    return "badge b-none";
  }

  function confidenceBadgeClass(conf) {
    if (conf === "high") return "badge b-high";
    if (conf === "medium") return "badge b-medium";
    if (conf === "low") return "badge b-low";
    return "badge b-none";
  }

  function formatMx(val) {
    if (val === true) return "Valid";
    if (val === false) return "Invalid / Null MX";
    return "Unknown";
  }

  function rowKey(r) {
    return (r.domain || "") + "::" + (r.company_name || "");
  }

  function matchesQuery(r, q) {
    if (!q) return true;
    const hay = [
      r.priority,
      r.company_name,
      r.domain,
      r.primary_name,
      r.primary_title,
      r.primary_email,
      r.notes,
      r.source_label,
      r.mail_provider,
      r.last_error
    ].join(" ").toLowerCase();
    return hay.indexOf(q) !== -1;
  }

  function sortRows(list) {
    const dir = state.sortDir === "asc" ? 1 : -1;
    const key = state.sortKey;
    return list.slice().sort((a, b) => {
      let cmp = 0;
      if (key === "priority") {
        cmp = (PRIO_RANK[a.priority] || 9) - (PRIO_RANK[b.priority] || 9);
      } else if (key === "jobs_30d") {
        cmp = (a.jobs_30d || 0) - (b.jobs_30d || 0);
      } else if (key === "employee_count") {
        const av = a.employee_count;
        const bv = b.employee_count;
        if (av === null && bv === null) cmp = 0;
        else if (av === null) return 1;
        else if (bv === null) return -1;
        else cmp = av - bv;
      } else if (key === "confidence") {
        cmp = (CONF_RANK[a.confidence] || 0) - (CONF_RANK[b.confidence] || 0);
      } else {
        cmp = (a.company_name || "").localeCompare(b.company_name || "", undefined, { sensitivity: "base" });
      }
      if (cmp !== 0) return cmp * dir;
      if (a.jobs_30d !== b.jobs_30d) return (b.jobs_30d - a.jobs_30d);
      return (a.domain || "").localeCompare(b.domain || "");
    });
  }

  function setFilter(filterId) {
    state.filter = filterId;
    state.focusedIndex = -1;
    updatePillStates();
    applyAndRender();
  }

  function renderPills() {
    els.pills.textContent = "";
    for (const f of FILTERS) {
      const count = rowsData.filter(f.test).length;
      const btn = el("button", "pill");
      btn.type = "button";
      btn.dataset.filterId = f.id;
      btn.setAttribute("aria-pressed", state.filter === f.id ? "true" : "false");
      btn.appendChild(el("span", "", f.label));
      btn.appendChild(el("span", "pill-count", String(count)));
      btn.addEventListener("click", () => setFilter(f.id));
      els.pills.appendChild(btn);
      if (f.sepAfter) {
        const sep = el("span", "pill-sep");
        sep.setAttribute("aria-hidden", "true");
        els.pills.appendChild(sep);
      }
    }
  }

  function updatePillStates() {
    for (const btn of els.pills.querySelectorAll(".pill")) {
      btn.setAttribute("aria-pressed", btn.dataset.filterId === state.filter ? "true" : "false");
    }
    for (const card of els.prioCards) {
      card.setAttribute("aria-pressed", card.dataset.priorityTarget === state.filter ? "true" : "false");
    }
  }

  function updateSortHeaders() {
    for (const th of els.sortHeaders) {
      if (th.dataset.sort === state.sortKey) {
        th.setAttribute("aria-sort", state.sortDir === "asc" ? "ascending" : "descending");
      } else {
        th.setAttribute("aria-sort", "none");
      }
    }
  }

  function buildDrawerRow(r) {
    const tr = el("tr", "drawer-row");
    const td = el("td");
    td.colSpan = 10;
    const inner = el("div", "drawer-inner");

    const secAlts = el("div", "drawer-section");
    secAlts.appendChild(el("h3", "", "Alternate contacts (" + r.alt_contacts.length + ")"));
    if (r.alt_parse_error) {
      secAlts.appendChild(el("div", "error-box", "Could not parse alt_contacts_json for this row."));
    } else if (!r.alt_contacts.length) {
      secAlts.appendChild(el("div", "notes-box", "No alternate contacts recorded."));
    } else {
      const list = el("div", "alt-list");
      for (const alt of r.alt_contacts) {
        const card = el("div", "alt-card");
        const top = el("div", "alt-top");
        const nameWrap = el("div");
        nameWrap.appendChild(el("div", "alt-name", alt.name || alt.email || "Unnamed contact"));
        if (alt.title) nameWrap.appendChild(el("div", "alt-title", alt.title));
        top.appendChild(nameWrap);
        if (alt.provider) top.appendChild(el("span", "badge b-none", alt.provider));
        card.appendChild(top);

        const meta = el("div", "alt-meta");
        if (alt.email) {
          meta.appendChild(el("span", "", alt.email));
          meta.appendChild(makeCopyButton(alt.email));
        }
        if (alt.email_status) {
          const stKey = alt.email_status.toLowerCase();
          meta.appendChild(el("span", verifiedBadgeClass(stKey), VERIFIED_LABELS[stKey] || alt.email_status));
        }
        const altLi = externalLink(alt.linkedin_url, "LinkedIn");
        if (altLi) meta.appendChild(altLi);
        if (meta.childNodes.length) card.appendChild(meta);
        list.appendChild(card);
      }
      secAlts.appendChild(list);
    }
    inner.appendChild(secAlts);

    const secDiag = el("div", "drawer-section");
    secDiag.appendChild(el("h3", "", "Enrichment diagnostics"));
    const dl = el("dl", "kv-grid");
    const addKv = (k, v, isNode) => {
      dl.appendChild(el("dt", "", k));
      const dd = el("dd");
      if (isNode && v) dd.appendChild(v);
      else dd.textContent = v || "\u2014";
      dl.appendChild(dd);
    };
    const pMeta = PRIO_LABELS[r.priority] || PRIO_LABELS.p3;
    addKv("Priority", pMeta.code + " " + pMeta.name);
    addKv("Domain", r.domain);
    addKv("Headcount source", r.headcount_source || "Not recorded");
    addKv("Size bucket", SIZE_LABELS[r.size_bucket] || r.size_bucket);
    addKv("MX valid", formatMx(r.mx_valid));
    if (r.mail_provider) addKv("Mail provider", r.mail_provider);
    addKv("Email type", EMAIL_TYPE_LABELS[r.primary_email_type] || r.primary_email_type);
    addKv("Email status", VERIFIED_LABELS[r.primary_email_verified] || r.primary_email_verified);
    addKv("Source provider", r.source_provider || "None");
    addKv("Alt contacts count", String(r.alt_contacts_count));
    const webLink = externalLink(r.company_website, r.company_website);
    addKv("Website", webLink || "\u2014", Boolean(webLink));
    const coLiLink = externalLink(r.company_linkedin_url, "Open company page");
    addKv("Company LinkedIn", coLiLink || "\u2014", Boolean(coLiLink));
    secDiag.appendChild(dl);
    inner.appendChild(secDiag);

    const secNotes = el("div", "drawer-section");
    secNotes.appendChild(el("h3", "", "Notes & errors"));
    secNotes.appendChild(el("div", "notes-box", r.notes || "No notes recorded."));
    if (r.last_error) {
      secNotes.appendChild(el("div", "error-box", "last_error: " + r.last_error));
    }
    inner.appendChild(secNotes);

    td.appendChild(inner);
    tr.appendChild(td);
    return tr;
  }

  function buildDataRow(r, idx) {
    const key = rowKey(r);
    const expanded = state.expanded.has(key);
    const tr = el("tr", "data-row" + (state.focusedIndex === idx ? " row-focused" : ""));
    tr.setAttribute("data-expanded", expanded ? "true" : "false");
    tr.setAttribute("data-row-index", String(idx));

    const toggleExpand = () => {
      state.focusedIndex = idx;
      if (state.expanded.has(key)) state.expanded.delete(key);
      else state.expanded.add(key);
      renderTable();
    };

    tr.addEventListener("click", (ev) => {
      const target = ev.target;
      if (target && target.closest && target.closest("a, button")) return;
      toggleExpand();
    });

    // 1. Priority
    const tdPrio = el("td");
    const pMeta = PRIO_LABELS[r.priority] || PRIO_LABELS.p3;
    const pBadge = el("span", pMeta.cls, pMeta.code);
    pBadge.setAttribute("title", pMeta.name);
    tdPrio.appendChild(pBadge);
    tr.appendChild(tdPrio);

    // 2. Company
    const tdComp = el("td");
    tdComp.appendChild(el("div", "company-name", r.company_name));
    const sub = el("div", "company-sub");
    if (r.domain) sub.appendChild(el("span", "", r.domain));
    const web = externalLink(r.company_website, "Site");
    if (web) {
      web.addEventListener("click", (e) => e.stopPropagation());
      sub.appendChild(web);
    }
    const coLi = externalLink(r.company_linkedin_url, "Company LI");
    if (coLi) {
      coLi.addEventListener("click", (e) => e.stopPropagation());
      sub.appendChild(coLi);
    }
    tdComp.appendChild(sub);
    tr.appendChild(tdComp);

    // 3. Jobs 30d
    const tdJobs = el("td", "num-cell");
    tdJobs.appendChild(el("span", "jobs-num", String(r.jobs_30d)));
    tr.appendChild(tdJobs);

    // 4. Employees
    const tdEmp = el("td", "num-cell");
    tdEmp.appendChild(el("div", "emp-main", r.employee_count !== null ? r.employee_count.toLocaleString() : "\u2014"));
    tdEmp.appendChild(el("div", "sub-meta", SIZE_LABELS[r.size_bucket] || "Unknown"));
    if (r.headcount_source) {
      tdEmp.appendChild(el("div", "sub-meta", r.headcount_source));
    }
    tr.appendChild(tdEmp);

    // 5. Contact & target
    const tdContact = el("td");
    if (r.primary_name) {
      tdContact.appendChild(el("div", "contact-name", r.primary_name));
    } else {
      tdContact.appendChild(el("div", "muted-dash", r.primary_email || r.primary_linkedin_url ? "Unnamed contact" : "\u2014"));
    }
    if (r.primary_title) {
      tdContact.appendChild(el("div", "contact-title", r.primary_title));
    }
    tdContact.appendChild(el("span", "role-tag", ROLE_LABELS[r.target_role] || ROLE_LABELS.unknown));
    tr.appendChild(tdContact);

    // 6. Email & status
    const tdEmail = el("td");
    if (r.primary_email) {
      const eRow = el("div", "email-row");
      const eAddr = el("span", "email-addr", r.primary_email);
      eAddr.setAttribute("title", r.primary_email);
      eRow.appendChild(eAddr);
      eRow.appendChild(makeCopyButton(r.primary_email));
      eRow.appendChild(makeDraftButton(r));
      tdEmail.appendChild(eRow);

      const sRow = el("div", "status-row");
      sRow.appendChild(
        el("span", verifiedBadgeClass(r.primary_email_verified), VERIFIED_LABELS[r.primary_email_verified] || r.primary_email_verified)
      );
      sRow.appendChild(
        el("span", "badge b-none", EMAIL_TYPE_LABELS[r.primary_email_type] || r.primary_email_type)
      );
      tdEmail.appendChild(sRow);
    } else if (r.primary_linkedin_url) {
      tdEmail.appendChild(el("span", "badge b-warn", "LinkedIn only"));
    } else {
      tdEmail.appendChild(el("span", "muted-dash", "\u2014"));
    }
    tr.appendChild(tdEmail);

    // 7. LinkedIn
    const tdLi = el("td");
    const personLi = externalLink(r.primary_linkedin_url, "Profile");
    if (personLi) {
      personLi.addEventListener("click", (e) => e.stopPropagation());
      tdLi.appendChild(personLi);
    } else if (r.company_linkedin_url) {
      const cLink = externalLink(r.company_linkedin_url, "Company");
      if (cLink) {
        cLink.addEventListener("click", (e) => e.stopPropagation());
        tdLi.appendChild(cLink);
      } else {
        tdLi.appendChild(el("span", "muted-dash", "\u2014"));
      }
    } else {
      tdLi.appendChild(el("span", "muted-dash", "\u2014"));
    }
    tr.appendChild(tdLi);

    // 8. Source
    const tdSrc = el("td");
    tdSrc.appendChild(el("span", "source-text", r.source_label || "None"));
    if (r.last_error) {
      const dot = el("span", "err-dot");
      dot.setAttribute("title", "Has enrichment error (expand row for details)");
      tdSrc.appendChild(dot);
    }
    if (r.alt_contacts.length > 0) {
      tdSrc.appendChild(el("div", "sub-meta", "+" + r.alt_contacts.length + " alt"));
    }
    tr.appendChild(tdSrc);

    // 9. Confidence
    const tdConf = el("td");
    tdConf.appendChild(el("span", confidenceBadgeClass(r.confidence), CONF_LABELS[r.confidence] || "None"));
    tr.appendChild(tdConf);

    // 10. Expand
    const tdExp = el("td", "expand-cell");
    const expBtn = el("button", "expand-btn");
    expBtn.type = "button";
    expBtn.setAttribute("aria-expanded", expanded ? "true" : "false");
    expBtn.setAttribute("aria-label", (expanded ? "Collapse details for " : "Expand details for ") + r.company_name);
    expBtn.appendChild(svgIcon(["m6 9 6 6 6-6"], 15, 2.2));
    expBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      toggleExpand();
    });
    tdExp.appendChild(expBtn);
    tr.appendChild(tdExp);

    return tr;
  }

  function updateRowFocusHighlight(scroll) {
    const dataRows = els.tbody.querySelectorAll("tr.data-row");
    for (const tr of dataRows) {
      const isFocused = Number(tr.dataset.rowIndex) === state.focusedIndex;
      tr.classList.toggle("row-focused", isFocused);
      if (isFocused && scroll && typeof tr.scrollIntoView === "function") {
        tr.scrollIntoView({ block: "nearest" });
      }
    }
  }

  function renderTable() {
    els.tbody.textContent = "";
    const list = state.filtered;
    els.count.textContent = "Showing " + list.length + " of " + rowsData.length + (rowsData.length === 1 ? " company" : " companies");

    if (!list.length) {
      els.empty.hidden = false;
      return;
    }
    els.empty.hidden = true;

    const frag = document.createDocumentFragment();
    list.forEach((r, idx) => {
      frag.appendChild(buildDataRow(r, idx));
      if (state.expanded.has(rowKey(r))) {
        frag.appendChild(buildDrawerRow(r));
      }
    });
    els.tbody.appendChild(frag);
  }

  function applyAndRender() {
    const activeFilter = FILTERS.find((f) => f.id === state.filter) || FILTERS[0];
    const q = state.query.trim().toLowerCase();
    const matched = rowsData.filter((r) => activeFilter.test(r) && matchesQuery(r, q));
    state.filtered = sortRows(matched);
    if (state.focusedIndex >= state.filtered.length) state.focusedIndex = -1;
    updateSortHeaders();
    renderTable();
  }

  function csvCell(value) {
    let text = value === null || value === undefined ? "" : String(value);
    if (/^[=+\-@\t\r]/.test(text) && !/^-?\d+(\.\d+)?$/.test(text)) {
      text = "'" + text;
    }
    if (/[",\r\n]/.test(text)) {
      return '"' + text.replace(/"/g, '""') + '"';
    }
    return text;
  }

  function exportFilteredCsv() {
    const cols = [
      "priority", "domain", "company_name", "company_website", "jobs_30d", "employee_count",
      "headcount_source", "size_bucket", "target_role", "primary_name", "primary_title",
      "primary_email", "primary_email_type", "primary_email_verified",
      "primary_linkedin_url", "company_linkedin_url", "mx_valid", "mail_provider",
      "source_provider", "confidence", "alt_contacts_count", "notes", "last_error"
    ];
    const lines = [cols.join(",")];
    for (const r of state.filtered) {
      lines.push(
        cols.map((k) => {
          if (k === "mx_valid") return csvCell(r.mx_valid === null ? "" : String(r.mx_valid));
          if (k === "priority") return csvCell((PRIO_LABELS[r.priority] || PRIO_LABELS.p3).code);
          return csvCell(r[k]);
        }).join(",")
      );
    }
    const blob = new Blob(["\uFEFF" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.setAttribute("href", url);
    a.setAttribute("download", "outreach_filtered.csv");
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast("Exported " + state.filtered.length + " rows to CSV");
  }

  // Priority card click toggles filter
  for (const card of els.prioCards) {
    card.addEventListener("click", () => {
      const target = card.dataset.priorityTarget;
      setFilter(state.filter === target ? "all" : target);
    });
  }

  // Search & Reset
  els.search.addEventListener("input", () => {
    state.query = els.search.value;
    state.focusedIndex = -1;
    els.searchWrap.classList.toggle("has-value", Boolean(state.query));
    applyAndRender();
  });

  els.searchClear.addEventListener("click", () => {
    els.search.value = "";
    state.query = "";
    state.focusedIndex = -1;
    els.searchWrap.classList.remove("has-value");
    applyAndRender();
    els.search.focus();
  });

  els.btnReset.addEventListener("click", () => {
    state.filter = "all";
    state.query = "";
    state.focusedIndex = -1;
    els.search.value = "";
    els.searchWrap.classList.remove("has-value");
    updatePillStates();
    applyAndRender();
  });

  // Sort headers
  for (const th of els.sortHeaders) {
    const btn = th.querySelector(".sort-btn");
    btn.addEventListener("click", () => {
      const key = btn.dataset.sortKey;
      if (state.sortKey === key) {
        state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
      } else {
        state.sortKey = key;
        state.sortDir = (key === "company" || key === "priority") ? "asc" : "desc";
      }
      state.focusedIndex = -1;
      applyAndRender();
    });
  }

  // Draft modal events
  els.draftClose.addEventListener("click", closeDraftModal);
  els.draftCancel.addEventListener("click", closeDraftModal);
  els.draftModal.addEventListener("click", (ev) => {
    if (ev.target === els.draftModal) closeDraftModal();
  });
  els.draftSubject.addEventListener("input", syncDraftMailto);
  els.draftText.addEventListener("input", syncDraftMailto);
  els.draftCopy.addEventListener("click", () => {
    const text = "Subject: " + els.draftSubject.value + "\n\n" + els.draftText.value;
    copyText(text, "Copied draft");
  });

  els.btnExportTop.addEventListener("click", exportFilteredCsv);
  els.btnPrint.addEventListener("click", () => window.print());

  // Keyboard shortcuts
  document.addEventListener("keydown", (ev) => {
    const target = ev.target;
    const tag = (target && target.tagName) ? target.tagName.toLowerCase() : "";
    const inEditable = tag === "input" || tag === "textarea" || tag === "select" || Boolean(target && target.isContentEditable);

    if (ev.key === "Escape") {
      if (!els.draftModal.hidden) {
        ev.preventDefault();
        closeDraftModal();
        return;
      }
      if (document.activeElement === els.search) {
        if (els.search.value) {
          els.search.value = "";
          state.query = "";
          els.searchWrap.classList.remove("has-value");
          applyAndRender();
        }
        els.search.blur();
        return;
      }
      if (state.expanded.size > 0) {
        state.expanded.clear();
        renderTable();
      }
      return;
    }

    if (!els.draftModal.hidden || inEditable || ev.metaKey || ev.ctrlKey || ev.altKey) {
      return;
    }

    if (ev.key === "/") {
      ev.preventDefault();
      els.search.focus();
      return;
    }

    if (ev.key === "j" && state.filtered.length) {
      ev.preventDefault();
      state.focusedIndex = state.focusedIndex < 0 ? 0 : Math.min(state.filtered.length - 1, state.focusedIndex + 1);
      updateRowFocusHighlight(true);
      return;
    }

    if (ev.key === "k" && state.filtered.length) {
      ev.preventDefault();
      state.focusedIndex = state.focusedIndex <= 0 ? 0 : state.focusedIndex - 1;
      updateRowFocusHighlight(true);
      return;
    }

    if (ev.key === "Enter" && state.focusedIndex >= 0 && state.focusedIndex < state.filtered.length) {
      if (tag === "button" || tag === "a") return;
      ev.preventDefault();
      const row = state.filtered[state.focusedIndex];
      const key = rowKey(row);
      if (state.expanded.has(key)) state.expanded.delete(key);
      else state.expanded.add(key);
      renderTable();
    }
  });

  renderPills();
  updatePillStates();
  applyAndRender();
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    raise SystemExit(main())
