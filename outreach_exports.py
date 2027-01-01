"""Offline exports for the company cache, the live board and the recipient list."""

import csv
import json
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

from contact_matching import company_size, work_email

CSV_FIELDS = [
    "domain", "company_name", "company_website", "jobs_30d", "employee_count",
    "employee_min", "employee_max", "headcount_source", "size_bucket", "target_role", "primary_name", "primary_title",
    "primary_email", "primary_email_type", "primary_email_verified",
    "primary_linkedin_url", "company_linkedin_url", "mx_valid",
    "source_provider", "confidence", "alt_contacts_count", "alt_contacts_json",
    "notes", "last_error", "updated_at",
]
JOB_FIELDS = [
    "source_table", "job_id", "contact_index", "job_title", "department", "location", "job_url",
    "published_at", "expiry_date", "match_status", "match_evidence", "review_email",
    "restricted", "recipient_restricted", "queue", *[k for k in CSV_FIELDS if not k.startswith("alt_contacts")],
]
EMAIL_FIELDS = [
    "primary_email", "primary_name", "primary_title", "target_role", "company_name",
    "domain", "employee_count", "primary_email_verified", "confidence", "source_provider",
    "restricted", "queue", "job_count", "job_title", "job_url", "job_refs",
]

QUEUES = {
    "verified": "Verified",
    "check_mailbox": "Check mailbox",
    "review_role": "Check role",
    "research": "Needs research",
    "restricted": "Restricted",
}


URL_FIELDS = frozenset({
    "job_url", "company_website", "primary_linkedin_url", "company_linkedin_url",
})


def _is_truthy(value):
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"true", "1", "yes", "y"}


def safe_http_url(value):
    text = str(value or "").strip()
    if not text or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return ""
    try:
        parsed = urlparse(text)
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    return text


def annotate_queue(rows):
    """Preserve the job's own warning and honor warnings on other listings for this person."""
    def address(row):
        return str(
            row.get("primary_email") or row.get("best_email") or row.get("review_email") or ""
        ).strip().lower()

    def is_opt_out(row):
        if _is_truthy(row.get("opt_out")):
            return True
        if _is_truthy(row.get("company_hold")) or (
            str(row.get("restriction_type") or row.get("hold_reason") or "").strip().lower() == "cooldown"
        ):
            return False
        return (
            _is_truthy(row.get("restricted"))
            or _is_truthy(row.get("outreach_restricted"))
            or _is_truthy(row.get("recipient_restricted"))
        )

    def is_restricted(row):
        return (
            _is_truthy(row.get("restricted"))
            or _is_truthy(row.get("outreach_restricted"))
            or _is_truthy(row.get("recipient_restricted"))
        )

    restricted = {address(r) for r in rows if is_opt_out(r)}
    restricted.discard("")
    for row in rows:
        email = address(row)
        row["recipient_restricted"] = email in restricted
        status = str(row.get("match_status") or "").strip()
        check = str(row.get("primary_email_verified") or row.get("email_status") or "").strip().lower()
        role = company_size(row)[1]
        domain = str(row.get("domain") or "").strip().lower()
        primary_email = str(row.get("primary_email") or row.get("best_email") or "").strip()
        review_email = str(row.get("review_email") or "").strip()
        email_host = email.partition("@")[2]
        if is_restricted(row) or row["recipient_restricted"]:
            queue = "restricted"
        elif (
            role == "unknown"
            or row.get("target_role") != role
            or not domain
            or not work_email(email, domain)
            or check == "invalid"
            or (row.get("mx_valid") is False and email_host == domain)
        ):
            queue = "research"
        elif status in {"job_lead", "department_lead"} and review_email:
            queue = "review_role"
        elif status == "verify_email" and review_email:
            queue = "check_mailbox"
        elif status == "matched" and primary_email and check in {"verified", "mx_valid"}:
            queue = "verified" if check == "verified" else "check_mailbox"
        else:
            queue = "research"
        row["queue"] = queue


def spreadsheet_value(value):
    """Avoid spreadsheet formulas in scraped text, including after whitespace or bare tab/CR."""
    if isinstance(value, str) and (
        value.startswith(("\t", "\r")) or value.lstrip().startswith(("=", "+", "-", "@"))
    ):
        return "'" + value
    return value


def write_csv(rows, path, fields=CSV_FIELDS):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            out = {
                k: spreadsheet_value(safe_http_url(row.get(k)) if k in URL_FIELDS else row.get(k))
                for k in fields
            }
            if "alt_contacts_json" in fields:
                for key in ("employee_min", "employee_max"):
                    out[key] = (row.get("discovery") or {}).get(key)
                alts = row.get("alt_contacts") or []
                out["alt_contacts_count"] = len(alts)
                out["alt_contacts_json"] = json.dumps(alts, ensure_ascii=False)
            writer.writerow(out)


def job_export(job, jd, company):
    """Explicitly avoid copying a domain's primary person into a job row."""
    row = {k: company.get(k) for k in (
        "headcount_source", "employee_count", "company_linkedin_url", "jobs_30d", "mx_valid",
        "last_error",
    )}
    row.update({k: job.get(k) for k in (
        "company_name", "company_website", "department", "location", "job_url", "published_at", "expiry_date",
    )})
    for key in ("employee_min", "employee_max"):
        row[key] = (company.get("discovery") or {}).get(key)
    row.update(contact_index=1, source_table=jd["source_table"], job_id=jd["job_id"], domain=jd["domain"],
               job_title=job.get("title"), updated_at=jd["updated_at"], **jd["outreach"])
    raw_notes = str(company.get("notes") or "")
    kept_notes = [
        m[0]
        for pat in (
            r"\bmx:(Microsoft 365|Google Workspace|\w+)",
            r"\bwikidata:Q\d+",
            r"\bsite_spa\b",
            r"\bheadcount_unknown\b",
            r"\blinkedin_only\b",
            r"Fuzzy headcount \(20-45\)\.",
        )
        for m in [re.search(pat, raw_notes)]
        if m
    ]
    row["notes"] = " ".join(kept_notes) or None
    return row


def recipient_rows(job_rows):
    """One entry per work address. Keep all source keys and prefer verified openings."""
    groups = defaultdict(list)
    for row in job_rows:
        if row["primary_email"] and row["match_status"] == "matched" and row["queue"] != "research":
            groups[row["primary_email"].lower()].append(row)
    for email, rows in sorted(groups.items()):
        best = max(
            rows,
            key=lambda r: (
                r.get("queue") == "verified",
                str(r.get("primary_email_verified") or "").strip().lower() == "verified",
                r.get("published_at") or "",
            ),
        )
        yield {
            **best,
            "primary_email": email,
            "job_count": len(rows),
            "restricted": best["recipient_restricted"],
            "job_refs": ", ".join(f"{r['source_table']}/{r['job_id']}" for r in rows),
        }
