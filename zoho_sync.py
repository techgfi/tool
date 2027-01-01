"""Batch-export enriched company contacts from Supabase to Zoho Sheet Data API v2."""

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import quote

import requests

from contact_matching import (
    company_candidates, department_match, role_category, small_company_founder, work_email,
    _clean_linkedin, _looks_like_person_name,
)
from outreach_exports import (
    QUEUES,
    _is_truthy,
    annotate_queue,
    safe_http_url,
    spreadsheet_value,
)
from outreach_priority import (
    PRIORITY_ZOHO_COLUMNS,
    _PRIORITY_ZOHO_INT_FIELDS,
    build_priority_queue,
    build_company_dept_gaps,
    format_priority_zoho_rows,
)
from responsibility import _canonical_name, _names_compatible, best_fits, scope_match
from scraper_utils import create_supabase_from_env, retry_call

ZOHO_DC_HOSTS = {
    "in": ("https://accounts.zoho.in", "https://sheet.zoho.in"),
    "com": ("https://accounts.zoho.com", "https://sheet.zoho.com"),
    "eu": ("https://accounts.zoho.eu", "https://sheet.zoho.eu"),
    "com.au": ("https://accounts.zoho.com.au", "https://sheet.zoho.com.au"),
    "jp": ("https://accounts.zoho.jp", "https://sheet.zoho.jp"),
}

SHEET_COLUMNS = [
    ("Domain", "domain"),
    ("Company", "company_name"),
    ("Jobs 30d", "jobs_30d"),
    ("Employees", "employee_count"),
    ("Headcount Source", "headcount_source"),
    ("Size Bucket", "size_bucket"),
    ("Target Role", "target_role"),
    ("Contact Name", "primary_name"),
    ("Title", "primary_title"),
    ("Email", "primary_email"),
    ("Email Type", "primary_email_type"),
    ("Email Status", "primary_email_verified"),
    ("LinkedIn", "primary_linkedin_url"),
    ("Company LinkedIn", "company_linkedin_url"),
    ("Confidence", "confidence"),
    ("Source", "source_provider"),
    ("Notes", "notes"),
    ("Updated At", "updated_at"),
]

_INT_FIELDS = {"jobs_30d", "employee_count"}
_COMPANY_URL_FIELDS = {"primary_linkedin_url", "company_linkedin_url"}
_SUPABASE_SELECT_FIELDS = ",".join(
    dict.fromkeys([src for _, src in SHEET_COLUMNS] + ["synced_to_zoho_at"])
)

DEFAULT_WORKSHEET_NAME = "Contacts"
DEFAULT_JOBS_WORKSHEET_NAME = "Job Outreach"
DEFAULT_PRIORITY_WORKSHEET_NAME = "Priority People"
_PRIORITY_DATE_COLUMNS = {"Newest Job Date"}
DEFAULT_DC = "in"
MAX_BATCH_SIZE = 1000
JOBS_BATCH_SIZE = 500
SUPABASE_PAGE_SIZE = 1000
SUPABASE_UPDATE_CHUNK = 100
DEFAULT_MIN_INTERVAL_SEC = 0.6  # <= 100 req/min, safely under Zoho's 120 req/min cap.
DEFAULT_MAX_RETRIES = 3
DEFAULT_TIMEOUT_SEC = 60
TOKEN_EXPIRY_SKEW_SEC = 60
RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_ERROR_CODES = {"2873"}  # Rare Zoho "too many actions" transient lock.
INVALID_TOKEN_CODES = {"2401", "2402"}
AUTH_ERROR_CODES = {"2401", "2402", "2403", "2404"}
MAX_TOKEN_REFRESHES_PER_RUN = 2  # Zoho throttles refresh_token calls to 10 / 10 min.

JOB_SHEET_COLUMNS = [
    ("Job Key", "job_key"),
    ("Live", "live"),
    ("Queue", "queue"),
    ("Company", "company_name"),
    ("Job Title", "title"),
    ("Department", "department"),
    ("Location", "location"),
    ("Employees", "employee_count"),
    ("Target Role", "target_role"),
    ("Target Email", "best_email"),
    ("Contact Name", "best_contact_name"),
    ("Contact Title", "best_contact_title"),
    ("Email Status", "email_status"),
    ("Confidence", "confidence"),
    ("Source", "best_email_source"),
    ("LinkedIn", "best_linkedin_url"),
    ("Restricted", "restricted_label"),
    ("Review Email", "review_email"),
    ("Review Name", "review_name"),
    ("Review Title", "review_title"),
    ("Match Status", "match_status"),
    ("Evidence", "evidence"),
    ("Job URL", "job_url"),
    ("Published At", "published_at"),
    ("Domain", "domain"),
    ("Company LinkedIn", "company_linkedin_url"),
    ("Synced At", "synced_at"),
]
_JOB_INT_FIELDS = {"employee_count"}
_JOB_URL_FIELDS = {"job_url", "best_linkedin_url", "company_linkedin_url"}
_JOB_DATE_COLUMNS = {"Published At"}
_JOB_VOLATILE_COLUMNS = {"Synced At"}
_JOB_QUEUE_ORDER = {label: idx for idx, label in enumerate(QUEUES.values())}
_VIEW_SELECT_FIELDS = ",".join((
    "source_table", "job_id", "published_at", "company_name", "domain", "title",
    "department", "location", "job_url", "employee_count", "size_bucket", "target_role",
    "best_email", "best_email_source", "best_contact_name", "best_contact_title",
    "best_linkedin_url", "company_linkedin_url", "email_status", "confidence",
    "hiring_clue", "enriched_at", "match_status", "match_evidence", "review_email",
    "outreach_restricted", "review_name", "review_title", "contact_index", "mapped_department", "headcount_source",
    "employee_min", "employee_max",
))

_REQUIRED_ZOHO_ENV = (
    "ZOHO_CLIENT_ID",
    "ZOHO_CLIENT_SECRET",
    "ZOHO_REFRESH_TOKEN",
    "ZOHO_WORKBOOK_ID",
)


class ZohoAPIError(RuntimeError):
    """Non-secret error raised for Zoho OAuth or Sheet Data API v2 failures."""

    def __init__(self, message, status_code=None, error_code=None, error_flags=()):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = str(error_code) if error_code is not None else None
        self.error_flags = frozenset(error_flags)


def resolve_zoho_hosts(dc):
    norm = (dc or DEFAULT_DC).strip().lower()
    if norm not in ZOHO_DC_HOSTS:
        supported = ", ".join(sorted(ZOHO_DC_HOSTS))
        raise ValueError(f"Unsupported ZOHO_DC {norm!r}; expected one of: {supported}")
    return norm, ZOHO_DC_HOSTS[norm]


_ISO_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2})(?::(\d{2})(?:\.(\d+))?)?)?"
    r"(Z|[+-]\d{2}(?::?\d{2})?)?$",
    re.IGNORECASE,
)
_THOUSANDS_RE = re.compile(r"^[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?$")
_COMPARE_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d-%b-%Y",
    "%d-%B-%Y",
    "%b %d, %Y",
    "%d %b %Y",
    "%m/%d/%Y",
    "%d/%m/%Y",
)


def _parse_ts(value):
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    match = _ISO_TS_RE.match(raw)
    if not match:
        return None
    date_part, hhmm, secs, frac_part, tz_part = match.groups()
    norm = date_part
    if hhmm:
        norm += f"T{hhmm}:{secs or '00'}"
        if frac_part:
            norm += f".{frac_part[:6].ljust(6, '0')}"
    if tz_part:
        if tz_part.upper() == "Z":
            norm += "+00:00"
        elif ":" in tz_part:
            norm += tz_part
        elif len(tz_part) == 3:
            norm += f"{tz_part}:00"
        else:
            norm += f"{tz_part[:3]}:{tz_part[3:]}"
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def needs_zoho_sync(row):
    """Return True when a company_contacts row has never synced or changed since sync."""
    synced_raw = row.get("synced_to_zoho_at")
    if synced_raw is None or not str(synced_raw).strip():
        return True
    synced_dt = _parse_ts(synced_raw)
    if synced_dt is None:
        return True
    updated_dt = _parse_ts(row.get("updated_at"))
    if updated_dt is None:
        return False
    return updated_dt > synced_dt


def _sanitize_cell(value, is_int=False, neutralize_formula=True):
    if value is None:
        return ""
    if is_int:
        if isinstance(value, bool):
            return ""
        if isinstance(value, int):
            return value
        text = str(value).strip()
        if not text:
            return ""
        num_text = text.replace(",", "") if _THOUSANDS_RE.match(text) else text
        try:
            return int(num_text)
        except ValueError:
            try:
                fval = float(num_text)
                if math.isfinite(fval) and fval.is_integer():
                    return int(fval)
            except ValueError:
                pass
            return spreadsheet_value(text) if neutralize_formula else text
    text = str(value).strip()
    return spreadsheet_value(text) if neutralize_formula else text


def map_contact_to_sheet_row(row):
    """Map a company_contacts dict or CSV row to leadership-readable Zoho Sheet columns."""
    out = {}
    for label, key in SHEET_COLUMNS:
        val = row.get(key)
        if key in _COMPANY_URL_FIELDS:
            val = safe_http_url(val)
        out[label] = _sanitize_cell(
            val,
            is_int=(key in _INT_FIELDS),
            neutralize_formula=(key not in _COMPANY_URL_FIELDS),
        )
    return out


def _dedupe_rows(rows):
    """Keep the newest record per lowercased domain while preserving deterministic order."""
    by_domain = {}
    order = []
    for row in rows:
        domain = str(row.get("domain") or "").strip().lower()
        if not domain:
            continue
        norm = dict(row)
        norm["domain"] = domain
        if domain not in by_domain:
            order.append(domain)
            by_domain[domain] = norm
            continue
        prev_ts = _parse_ts(by_domain[domain].get("updated_at"))
        curr_ts = _parse_ts(norm.get("updated_at"))
        if prev_ts is None or (curr_ts is not None and curr_ts >= prev_ts):
            by_domain[domain] = norm
    return [by_domain[d] for d in order]


def _chunked(items, size):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _safe_json(resp):
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _parse_retry_after(headers, default_delay):
    raw = (headers or {}).get("Retry-After")
    if raw is None:
        return default_delay
    try:
        val = float(str(raw).strip())
        return min(max(val, 0.0), 60.0)
    except ValueError:
        return default_delay


def _classify_error_flags(error_code, raw_message):
    msg = str(raw_message or "").lower()
    flags = set()
    if "worksheet" in msg and "not found" in msg:
        flags.add("worksheet_not_found")
    if "worksheet" in msg and ("already exist" in msg or "duplicate" in msg):
        flags.add("worksheet_already_exists")
    if error_code == "2884" or any(
        hint in msg for hint in ("no record", "empty", "no data", "no content", "blank")
    ):
        flags.add("blank_sheet")
    if error_code == "2884" or any(
        hint in msg for hint in ("no record", "empty", "no data", "no header")
    ):
        flags.add("empty_records")
    return frozenset(flags)


def _find_worksheet(sheets, target):
    folded = target.casefold()
    for name in sheets:
        if name.casefold() == folded:
            return name
    return None


class ZohoSheetClient:
    """Zoho Sheet Data API v2 client with in-memory OAuth caching, pacing, and retries."""

    def __init__(
        self,
        client_id,
        client_secret,
        refresh_token,
        workbook_id,
        worksheet_name=DEFAULT_WORKSHEET_NAME,
        dc=DEFAULT_DC,
        session=None,
        min_interval_sec=DEFAULT_MIN_INTERVAL_SEC,
        max_retries=DEFAULT_MAX_RETRIES,
        timeout=DEFAULT_TIMEOUT_SEC,
        sleep_fn=time.sleep,
        clock_fn=time.monotonic,
        max_token_refreshes=MAX_TOKEN_REFRESHES_PER_RUN,
    ):
        self.dc, (self.accounts_host, self.sheet_host) = resolve_zoho_hosts(dc)
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self.workbook_id = workbook_id.strip()
        self.worksheet_name = (worksheet_name or DEFAULT_WORKSHEET_NAME).strip()
        self.session = session or requests.Session()
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self.max_retries = max(0, int(max_retries))
        self.timeout = timeout
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._max_token_refreshes = max(1, int(max_token_refreshes))

        self._access_token = None
        self._token_expires_at = 0.0
        self.token_refreshes = 0
        self._last_sheet_call_at = None

    def _scrub(self, text):
        cleaned = str(text or "")
        for secret in (
            self._client_id,
            self._client_secret,
            self._refresh_token,
            self._access_token,
            self.workbook_id,
        ):
            if secret:
                cleaned = cleaned.replace(secret, "[REDACTED]")
        return cleaned[:300]

    def _pace(self):
        if self.min_interval_sec <= 0 or self._last_sheet_call_at is None:
            self._last_sheet_call_at = self._clock()
            return
        elapsed = self._clock() - self._last_sheet_call_at
        wait = self.min_interval_sec - elapsed
        if wait > 0:
            self._sleep(wait)
        self._last_sheet_call_at = self._clock()

    def get_access_token(self, force_refresh=False):
        """Return a cached 1-hour Zoho OAuth access token, refreshing only when needed."""
        now = self._clock()
        if (
            not force_refresh
            and self._access_token
            and now < self._token_expires_at
        ):
            return self._access_token
        if self.token_refreshes >= self._max_token_refreshes:
            raise ZohoAPIError(
                f"Zoho token refresh cap ({self._max_token_refreshes}) reached for this run"
            )

        url = f"{self.accounts_host}/oauth/v2/token"
        payload = {
            "grant_type": "refresh_token",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            "refresh_token": self._refresh_token,
        }
        last_err = None
        for attempt in range(self.max_retries + 1):
            self.token_refreshes += 1
            try:
                resp = self.session.post(
                    url, data=payload, timeout=self.timeout, allow_redirects=False
                )
            except requests.RequestException as exc:
                last_err = ZohoAPIError(
                    f"Zoho OAuth request failed ({type(exc).__name__})"
                )
                if attempt < self.max_retries and self.token_refreshes < self._max_token_refreshes:
                    self._sleep(min(2.0 ** attempt, 30.0))
                    continue
                raise last_err from None

            data = _safe_json(resp)
            status = getattr(resp, "status_code", 0)
            if 300 <= status < 400:
                raise ZohoAPIError(
                    f"Zoho OAuth unexpected redirect (status={status})",
                    status_code=status,
                )
            if status in RETRY_STATUSES:
                last_err = ZohoAPIError(
                    f"Zoho OAuth HTTP {status}", status_code=status
                )
                if attempt < self.max_retries and self.token_refreshes < self._max_token_refreshes:
                    delay = _parse_retry_after(getattr(resp, "headers", None), 2.0 ** attempt)
                    self._sleep(delay)
                    continue
                raise last_err

            if status >= 400 or data.get("error"):
                err_code = self._scrub(data.get("error") or f"http_{status}")
                raise ZohoAPIError(
                    f"Zoho OAuth failed (status={status}, error={err_code})",
                    status_code=status,
                    error_code=err_code if data.get("error") else None,
                )

            token = data.get("access_token")
            if not token:
                raise ZohoAPIError("Zoho OAuth response missing access_token", status_code=status)

            try:
                expires_in = int(data.get("expires_in") or 3600)
            except (TypeError, ValueError):
                expires_in = 3600
            self._access_token = str(token)
            self._token_expires_at = self._clock() + max(expires_in - TOKEN_EXPIRY_SKEW_SEC, 60)
            return self._access_token

        raise last_err or ZohoAPIError("Zoho OAuth failed")

    def _sheet_request(self, http_method, api_method, params=None, form_data=None, *, retry_transient=None):
        """Send a paced, retried Zoho Sheet API v2 call with single 401 token refresh."""
        url = f"{self.sheet_host}/api/v2/{quote(self.workbook_id, safe='')}?method={quote(api_method, safe='')}"
        can_retry = (api_method != "worksheet.records.add") if retry_transient is None else bool(retry_transient)
        refreshed_for_401 = False
        attempt = 0

        while True:
            token = self.get_access_token(force_refresh=False)
            headers = {"Authorization": f"Zoho-oauthtoken {token}"}
            if http_method == "POST":
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            self._pace()

            try:
                if http_method == "GET":
                    resp = self.session.get(
                        url, params=params, headers=headers, timeout=self.timeout, allow_redirects=False
                    )
                else:
                    resp = self.session.post(
                        url, data=form_data, headers=headers, timeout=self.timeout, allow_redirects=False
                    )
            except requests.RequestException as exc:
                if can_retry and attempt < self.max_retries:
                    self._sleep(min(2.0 ** attempt, 30.0))
                    attempt += 1
                    continue
                raise ZohoAPIError(
                    f"Zoho Sheet {api_method} network error ({type(exc).__name__})"
                ) from None

            status = getattr(resp, "status_code", 0)
            data = _safe_json(resp)
            error_code = str(data.get("error_code")) if data.get("error_code") is not None else None
            safe_code = self._scrub(error_code) if error_code is not None else None

            if (status == 401 or error_code in INVALID_TOKEN_CODES) and not refreshed_for_401:
                refreshed_for_401 = True
                self._access_token = None
                self._token_expires_at = 0.0
                if self.token_refreshes < self._max_token_refreshes:
                    self.get_access_token(force_refresh=True)
                    continue
                raise ZohoAPIError(
                    f"Zoho Sheet {api_method} unauthorized after token refresh cap",
                    status_code=status,
                    error_code=safe_code,
                )

            if status in RETRY_STATUSES or error_code in RETRY_ERROR_CODES:
                if can_retry and attempt < self.max_retries:
                    delay = _parse_retry_after(getattr(resp, "headers", None), 2.0 ** attempt)
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise ZohoAPIError(
                    f"Zoho Sheet {api_method} failed with HTTP {status}",
                    status_code=status,
                    error_code=safe_code,
                )

            if 300 <= status < 400:
                raise ZohoAPIError(
                    f"Zoho Sheet {api_method} unexpected redirect (status={status})",
                    status_code=status,
                )

            if status >= 400 or data.get("status") == "failure" or error_code is not None:
                flags = _classify_error_flags(
                    error_code,
                    data.get("error_message") or data.get("message") or "",
                )
                raise ZohoAPIError(
                    f"Zoho Sheet {api_method} error (status={status}, code={safe_code})",
                    status_code=status,
                    error_code=safe_code,
                    error_flags=flags,
                )

            if data.get("status") != "success":
                raise ZohoAPIError(
                    f"Zoho Sheet {api_method} unexpected response (status={status})",
                    status_code=status,
                    error_code=safe_code,
                )
            return data

    def list_worksheets(self):
        """Return existing worksheet names in workbook order."""
        data = self._sheet_request("GET", "worksheet.list")
        out = []
        for entry in data.get("worksheet_names") or []:
            if isinstance(entry, dict):
                name = str(entry.get("worksheet_name") or "").strip()
                if name:
                    out.append(name)
        return out

    def create_worksheet(self, worksheet_name=None):
        """Create a new worksheet tab in the workbook without modifying existing tabs."""
        target = (worksheet_name or self.worksheet_name).strip()
        if not target:
            raise ValueError("Worksheet name must not be empty")
        try:
            return self._sheet_request(
                "POST",
                "worksheet.insert",
                form_data={"worksheet_name": target},
            )
        except ZohoAPIError as exc:
            if "worksheet_already_exists" in exc.error_flags:
                existing = _find_worksheet(self.list_worksheets(), target)
                if existing is not None:
                    return {
                        "status": "success",
                        "already_exists": True,
                        "worksheet_name": existing,
                    }
            raise

    def set_headers(self, headers):
        """Write Row 1 header labels via worksheet.csvdata.set (required before records.add)."""
        buf = io.StringIO()
        csv.writer(buf, lineterminator="").writerow(headers)
        return self._sheet_request(
            "POST",
            "worksheet.csvdata.set",
            form_data={
                "worksheet_name": self.worksheet_name,
                "row": "1",
                "column": "1",
                "data": buf.getvalue(),
            },
        )

    def fetch_headers(self, end_column=None):
        """Return Row 1 header values (1..end_column), or [] when Row 1 is blank."""
        col_count = int(end_column) if end_column is not None else len(SHEET_COLUMNS)
        try:
            data = self._sheet_request(
                "GET",
                "range.content.get",
                params={
                    "worksheet_name": self.worksheet_name,
                    "start_row": "1",
                    "end_row": "1",
                    "start_column": "1",
                    "end_column": str(col_count),
                },
            )
        except ZohoAPIError as exc:
            if (
                exc.status_code in (401, 403, 404)
                or exc.error_code in AUTH_ERROR_CODES
                or "worksheet_not_found" in exc.error_flags
            ):
                raise
            if exc.error_code == "2884" or "blank_sheet" in exc.error_flags:
                return []
            raise

        by_col = {}
        for row_obj in data.get("range_details") or []:
            if not isinstance(row_obj, dict):
                continue
            try:
                r_idx = int(row_obj.get("row_index") or 1)
            except (TypeError, ValueError):
                continue
            if r_idx != 1:
                continue
            for cell in row_obj.get("row_details") or []:
                if not isinstance(cell, dict) or cell.get("column_index") is None:
                    continue
                try:
                    c_idx = int(cell["column_index"])
                except (TypeError, ValueError):
                    continue
                val = "" if cell.get("content") is None else str(cell.get("content")).strip()
                if c_idx >= 1 and val:
                    by_col[c_idx] = val

        if not by_col:
            return []
        return [by_col.get(i, "") for i in range(1, max(by_col) + 1)]

    def fetch_existing_records(self, key_column="Domain"):
        """Return mapping of lowercased key_column -> record dict (with int row_index)."""
        index = {}
        seen_row_indices = set()
        start_index = 1
        key_lower = key_column.lower()

        while True:
            try:
                data = self._sheet_request(
                    "GET",
                    "worksheet.records.fetch",
                    params={
                        "worksheet_name": self.worksheet_name,
                        "header_row": "1",
                        "records_start_index": str(start_index),
                        "count": str(MAX_BATCH_SIZE),
                    },
                )
            except ZohoAPIError as exc:
                if (
                    exc.status_code in (401, 403, 404)
                    or exc.error_code in AUTH_ERROR_CODES
                    or "worksheet_not_found" in exc.error_flags
                ):
                    raise
                if exc.error_code == "2884" or "empty_records" in exc.error_flags:
                    if start_index == 1:
                        return {}
                    break
                raise

            records = data.get("records") or []
            if not records:
                break

            new_rows_seen = 0
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                row_idx_raw = rec.get("row_index")
                row_idx = None
                if row_idx_raw is not None:
                    try:
                        row_idx = int(row_idx_raw)
                    except (TypeError, ValueError):
                        row_idx = None
                if row_idx is not None:
                    if row_idx in seen_row_indices:
                        continue
                    seen_row_indices.add(row_idx)
                    new_rows_seen += 1

                raw_key = rec.get(key_column)
                if raw_key is None:
                    raw_key = rec.get(key_lower)
                key = str(raw_key or "").strip().lower()
                if key and row_idx is not None and key not in index:
                    norm_rec = dict(rec)
                    norm_rec["row_index"] = row_idx
                    index[key] = norm_rec

            if len(records) < MAX_BATCH_SIZE or new_rows_seen == 0:
                break
            start_index += len(records)

        return index

    def fetch_existing_rows(self):
        """Return mapping of lowercased Domain -> 1-based row_index across all pages."""
        return {
            dom: rec["row_index"]
            for dom, rec in self.fetch_existing_records("Domain").items()
        }

    def add_records(self, sheet_rows):
        """Append <= 1,000 mapped row dicts via worksheet.records.add."""
        if not sheet_rows:
            return {"status": "success"}
        if len(sheet_rows) > MAX_BATCH_SIZE:
            raise ValueError(f"Batch size {len(sheet_rows)} exceeds Zoho limit of {MAX_BATCH_SIZE}")
        return self._sheet_request(
            "POST",
            "worksheet.records.add",
            form_data={
                "worksheet_name": self.worksheet_name,
                "header_row": "1",
                "json_data": json.dumps(sheet_rows, ensure_ascii=False),
            },
        )

    def update_records(self, sheet_rows_with_index):
        """Update <= 1,000 mapped row dicts (each containing row_index) via worksheet.jsondata.set."""
        if not sheet_rows_with_index:
            return {"status": "success"}
        if len(sheet_rows_with_index) > MAX_BATCH_SIZE:
            raise ValueError(
                f"Batch size {len(sheet_rows_with_index)} exceeds Zoho limit of {MAX_BATCH_SIZE}"
            )
        return self._sheet_request(
            "POST",
            "worksheet.jsondata.set",
            form_data={
                "worksheet_name": self.worksheet_name,
                "header_row": "1",
                "json_data": json.dumps(sheet_rows_with_index, ensure_ascii=False),
            },
        )


def _missing_zoho_env(env):
    return [key for key in _REQUIRED_ZOHO_ENV if not str(env.get(key) or "").strip()]


def _create_supabase_client(env):
    if env is os.environ:
        return create_supabase_from_env()
    url = str(env.get("SUPABASE_URL") or "").strip()
    key = (
        str(env.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
        or str(env.get("SUPABASE_KEY") or "").strip()
    )
    if not url or not key:
        raise ValueError("Missing SUPABASE_URL or SUPABASE_KEY")
    from supabase import create_client

    return create_client(url, key)


def fetch_pending_contacts(db, page_size=SUPABASE_PAGE_SIZE):
    """Fetch company_contacts rows where synced_to_zoho_at IS NULL or updated_at > synced_to_zoho_at."""
    all_rows = []
    offset = 0
    while True:
        resp = retry_call(
            lambda o=offset: db.table("company_contacts")
            .select(_SUPABASE_SELECT_FIELDS)
            .order("updated_at")
            .order("domain")
            .range(o, o + page_size - 1)
            .execute()
        )
        batch = getattr(resp, "data", None) or []
        all_rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return [row for row in all_rows if needs_zoho_sync(row)]


def fetch_live_job_outreach(db, page_size=SUPABASE_PAGE_SIZE):
    """Fetch all live job-level outreach decisions from public.v_job_outreach_contacts."""
    all_rows = []
    offset = 0
    while True:
        resp = retry_call(
            lambda o=offset: db.table("v_job_outreach_contacts")
            .select(_VIEW_SELECT_FIELDS)
            .order("source_table")
            .order("job_id")
            .order("contact_index")
            .range(o, o + page_size - 1)
            .execute()
        )
        batch = getattr(resp, "data", None) or []
        all_rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return all_rows


_RANGE_HEADCOUNT_SOURCES = frozenset({
    "reported_range", "site_range", "listing_range", "conflict",
})
_WEAK_HEADCOUNT_SOURCES = frozenset({
    "site_text", "spa", "company_description", "job_description", "llm_site", "llm_jd",
})
_EMAIL_STATUS_ORDER = {
    "verified": 0, "mx_valid": 1, "unverified": 2, "unknown": 3, "": 3, "invalid": 4,
}
_MATCH_STATUS_ORDER = {"job_lead": 0, "department_lead": 1}
_OVERLAYABLE_EMAIL_STATUSES = frozenset({"", "unknown", "unverified", "mx_valid"})
_MAX_HEADCOUNT_EVIDENCE_SOURCES = 5
_MAX_HEADCOUNT_EVIDENCE_LEN = 180


def _record_email_verdict(bucket, email, status):
    email_low = str(email or "").strip().lower()
    status_low = str(status or "").strip().lower()
    if status_low == "valid":
        status_low = "verified"
    if email_low and status_low in {"verified", "invalid"}:
        if status_low == "invalid" or bucket.get(email_low) != "invalid":
            bucket[email_low] = status_low


def fetch_company_context(db, page_size=SUPABASE_PAGE_SIZE, domains=None):
    """Fetch ({domain: discovery}, {domain: {email: 'verified'|'invalid'}}) from company_contacts."""
    if db is None:
        return {}, {}
    select_fields = (
        "domain,discovery,primary_email,primary_email_verified,alt_contacts,"
        "primary_name,primary_title,primary_linkedin_url,source_provider,manual_override"
    )
    discoveries = {}
    email_statuses = {}
    domain_chunks = None
    if domains is not None:
        unique_domains = sorted({str(d or "").strip().lower() for d in domains if str(d or "").strip()})
        if not unique_domains:
            return {}, {}
        domain_chunks = list(_chunked(unique_domains, SUPABASE_UPDATE_CHUNK))
    try:
        chunks = [None] if domain_chunks is None else domain_chunks
        for chunk in chunks:
            offset = 0
            while True:
                def _run(o=offset, c=chunk):
                    query = db.table("company_contacts").select(select_fields)
                    if c is not None:
                        query = query.in_("domain", c)
                    return query.order("domain").range(o, o + page_size - 1).execute()

                resp = retry_call(_run)
                batch = getattr(resp, "data", None) or []
                for row in batch:
                    if not isinstance(row, dict):
                        continue
                    domain = str(row.get("domain") or "").strip().lower()
                    if not domain:
                        continue
                    discovery = row.get("discovery")
                    verdicts = {}
                    if isinstance(discovery, dict):
                        profiles = [p for p in company_candidates(row) if not p.get("email")
                                    and "/in/" in _clean_linkedin(p.get("linkedin_url"))
                                    and _looks_like_person_name(p.get("name"))]
                        discoveries[domain] = dict(discovery, profiles=profiles) if profiles else discovery
                        checks = discovery.get("checks")
                        if isinstance(checks, dict):
                            for email_key, verdict in checks.items():
                                _record_email_verdict(verdicts, email_key, verdict)
                    _record_email_verdict(
                        verdicts, row.get("primary_email"), row.get("primary_email_verified")
                    )
                    alts = row.get("alt_contacts")
                    if isinstance(alts, list):
                        for alt in alts:
                            if isinstance(alt, dict):
                                _record_email_verdict(
                                    verdicts,
                                    alt.get("email"),
                                    alt.get("email_status") or alt.get("verified"),
                                )
                    if verdicts:
                        email_statuses[domain] = verdicts
                if len(batch) < page_size:
                    break
                offset += page_size
    except Exception as exc:
        print(
            f"Warning: fetch_company_context failed ({type(exc).__name__}); "
            "continuing without company provenance",
            file=sys.stderr,
        )
        return {}, {}
    return discoveries, email_statuses


def fetch_company_discoveries(db, page_size=SUPABASE_PAGE_SIZE):
    """Fetch {domain: discovery} from company_contacts, failing soft to {} on error."""
    return fetch_company_context(db, page_size=page_size)[0]


def _positive_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value or "").strip()
    if re.fullmatch(r"[1-9][0-9]{0,6}", text):
        return int(text)
    return None


def _fmt_headcount_band(lo, hi):
    lo_i, hi_i = _positive_int(lo), _positive_int(hi)
    if lo_i is None or hi_i is None or lo_i > hi_i:
        return ""
    if lo_i == hi_i:
        return str(lo_i)
    return f"{lo_i}+" if hi_i >= 5_000_000 else f"{lo_i}-{hi_i}"


def _short_raw_note(raw_text):
    """Return a concise, safe note (preferring a 4-digit year) for single-source evidence."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw_text or "")).strip()
    if not text:
        return ""
    if m := re.search(r"\b((?:19|20)\d{2})\b", text):
        return f"({m.group(1)})"
    if (
        len(text) <= 24
        and "http://" not in text.lower()
        and "https://" not in text.lower()
        and "<" not in text
        and ">" not in text
        and "@" not in text
        and "[" not in text
        and "]" not in text
        and not text.lstrip().startswith(("=", "+", "-", "@"))
    ):
        return f"({text})"
    return ""


def _token_bounds(token):
    if re.fullmatch(r"[1-9][0-9]*", token):
        n = int(token)
        return (n, n)
    if m := re.fullmatch(r"([1-9][0-9]*)\+", token):
        return (int(m.group(1)), 5_000_000)
    if m := re.fullmatch(r"([1-9][0-9]*)-([1-9][0-9]*)", token):
        return (int(m.group(1)), int(m.group(2)))
    if m := re.fullmatch(r"<=([1-9][0-9]*)", token):
        return (1, int(m.group(1)))
    return None


def _format_headcount_evidence(headcount_source, discovery):
    """Format the Col V Headcount [...] prefix from optional company_contacts.discovery."""
    source = re.sub(r"\s+", " ", str(headcount_source or "")).strip()
    if not source:
        return ""
    disc = discovery if isinstance(discovery, dict) else {}
    hc_ev = disc.get("headcount_evidence") if isinstance(disc.get("headcount_evidence"), dict) else {}

    if source not in _RANGE_HEADCOUNT_SOURCES:
        entries = hc_ev.get(source)
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                url = safe_http_url(entry.get("url"))
                note = _short_raw_note(entry.get("raw_text"))
                if url:
                    if note:
                        with_note = f"Headcount [{source} · {url} {note}]"
                        if len(with_note) <= _MAX_HEADCOUNT_EVIDENCE_LEN:
                            return with_note
                    candidate = f"Headcount [{source} · {url}]"
                    if len(candidate) <= _MAX_HEADCOUNT_EVIDENCE_LEN:
                        return candidate
            for entry in entries:
                if isinstance(entry, dict) and (note := _short_raw_note(entry.get("raw_text"))):
                    candidate = f"Headcount [{source} {note}]"
                    if len(candidate) <= _MAX_HEADCOUNT_EVIDENCE_LEN:
                        return candidate
        return f"Headcount [{source}]"

    by_source = {}
    reported_ev_bands = set()

    def add(key, token):
        clean_key = re.sub(r"\s+", " ", str(key or "")).strip()
        if clean_key and token:
            by_source.setdefault(clean_key, set()).add(token)

    claims = disc.get("headcount_claims")
    if isinstance(claims, dict):
        for key, vals in claims.items():
            if not isinstance(vals, (list, tuple)):
                continue
            for val in vals:
                if (n := _positive_int(val)) is not None:
                    add(key, str(n))

    for key, entries in hc_ev.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if (n := _positive_int(entry.get("count"))) is not None:
                add(key, str(n))
            elif (band := _fmt_headcount_band(entry.get("min"), entry.get("max"))):
                add(key, band)
                if str(key or "").strip().lower() not in {"site_text", "spa", "listing"}:
                    reported_ev_bands.add(band)
            elif (lo := _positive_int(entry.get("min"))) is not None:
                token = f"{lo}+"
                add(key, token)
                if str(key or "").strip().lower() not in {"site_text", "spa", "listing"}:
                    reported_ev_bands.add(token)
            elif (hi := _positive_int(entry.get("max"))) is not None:
                add(key, f"<={hi}")

    for field, label in (
        ("listing_bands", "listing"),
        ("reported_bands", "reported"),
        ("site_bands", "site"),
    ):
        bands = disc.get(field)
        if not isinstance(bands, (list, tuple)):
            continue
        for item in bands:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            band = _fmt_headcount_band(item[0], item[1])
            if not band:
                continue
            if field == "reported_bands" and band in reported_ev_bands:
                continue
            add(label, band)

    if not by_source:
        return f"Headcount [{source}]"

    def _tok_key(tok):
        m = re.search(r"\d+", tok)
        return (int(m.group(0)) if m else 0, tok)

    all_bounds = [b for vs in by_source.values() for t in vs if (b := _token_bounds(t))]
    straddles_30 = bool(
        source == "conflict"
        and any(lo < 30 for lo, _ in all_bounds)
        and any(hi >= 30 for _, hi in all_bounds)
    )
    if source == "conflict" and all_bounds:
        min_lo = min(lo for lo, _ in all_bounds)
        max_hi = max(hi for _, hi in all_bounds)

        def _src_key(item):
            key, tokens = item
            bs = [b for t in tokens if (b := _token_bounds(t))]
            is_outlier = any(lo == min_lo or hi == max_hi for lo, hi in bs)
            is_weak = key in _WEAK_HEADCOUNT_SOURCES
            return (0 if is_outlier else 1, 1 if is_weak else 0, key)

        ordered = sorted(by_source.items(), key=_src_key)
    else:
        ordered = sorted(by_source.items())

    items = [
        f"{key}={'/'.join(sorted(tokens, key=_tok_key))}"
        for key, tokens in ordered
    ]
    label = "conflict (<30 vs 30+)" if straddles_30 else source
    prefix = f"Headcount [{label}: "
    suffix = "]"
    shown = []
    total = len(items)
    for idx, item in enumerate(items[:_MAX_HEADCOUNT_EVIDENCE_SOURCES]):
        rem = total - (idx + 1)
        tail = f", +{rem}" if rem > 0 else ""
        candidate = prefix + ", ".join(shown + [item]) + tail + suffix
        if len(candidate) > _MAX_HEADCOUNT_EVIDENCE_LEN:
            if not shown:
                max_item = max(0, _MAX_HEADCOUNT_EVIDENCE_LEN - len(prefix) - len(tail) - len(suffix))
                eq = item.find("=")
                val_part = item[eq:] if eq != -1 else ""
                room = max(0, max_item - len(val_part) - 3)
                trimmed = (item[:room] + "..." + val_part) if room > 0 and len(val_part) + 3 < max_item else item[:max_item]
                shown.append(trimmed)
            break
        shown.append(item)
    rem = total - len(shown)
    tail = f", +{rem}" if rem > 0 else ""
    return prefix + ", ".join(shown) + tail + suffix


def _overlay_review_email_status(row, best_email, review_email, email_statuses):
    email_status = str(row.get("email_status") or row.get("primary_email_verified") or "unknown").strip().lower()
    target_email = best_email or review_email
    if target_email and email_status in _OVERLAYABLE_EMAIL_STATUSES:
        domain_key = str(row.get("domain") or "").strip().lower()
        if best_email and not work_email(best_email, domain_key):
            return email_status
        verdict = (
            (email_statuses.get(domain_key) or {}).get(target_email.lower())
            if isinstance(email_statuses, dict)
            else None
        )
        if verdict in {"verified", "invalid"}:
            return verdict
    return email_status


def _prepare_job_rows(raw_rows, synced_at_iso, discoveries=None, email_statuses=None, held_domains=()):
    """Dedupe by listing and contact position, classify queues via outreach_exports, and sort."""
    held_set = {str(d or "").strip().lower() for d in (held_domains or ()) if str(d or "").strip()}
    by_key = {}
    for raw in raw_rows or []:
        source_table = str(raw.get("source_table") or "").strip()
        job_id = str(raw.get("job_id") or "").strip()
        if not source_table or not job_id:
            continue
        key = f"{source_table}/{job_id}"
        index = str(raw.get("contact_index") or "1")
        if index.isdecimal() and index != "1":
            key += f"/{index}"
        by_key[key] = dict(raw, job_key=key)

    work_rows = []
    for row in by_key.values():
        emp_raw = row.get("employee_count")
        emp_parsed = _sanitize_cell(emp_raw, is_int=True, neutralize_formula=False)
        best_email = str(row.get("best_email") or row.get("primary_email") or "").strip()
        review_email = str(row.get("review_email") or "").strip()
        email_status = _overlay_review_email_status(row, best_email, review_email, email_statuses)
        work_rows.append({
            **row,
            "employee_count": emp_parsed if isinstance(emp_parsed, int) else emp_raw,
            "email_status": email_status,
            "primary_email_verified": email_status,
            "restricted": _is_truthy(row.get("restricted")) or _is_truthy(row.get("outreach_restricted")),
        })
    annotate_queue(work_rows)

    prepared = []
    for row, wrow in zip(by_key.values(), work_rows):
        queue_key = wrow["queue"]
        domain_key = str(row.get("domain") or "").strip().lower()
        is_held = domain_key in held_set and queue_key != "restricted"
        queue = "Held (7d cooldown)" if (is_held and queue_key == "verified") else QUEUES[queue_key]
        is_restricted = queue_key == "restricted"
        best_email = str(row.get("best_email") or row.get("primary_email") or "").strip()
        review_email = str(row.get("review_email") or "").strip()
        match_status = str(row.get("match_status") or "pending").strip()
        email_status = str(wrow.get("email_status") or "unknown").strip()
        target_role = str(row.get("target_role") or "unknown").strip()
        headcount_source = str(row.get("headcount_source") or "").strip()

        title = str(row.get("title") or row.get("job_title") or "").strip()
        evidence = str(row.get("match_evidence") or row.get("hiring_clue") or "").strip()
        employees = row.get("employee_count")
        if not employees and row.get("employee_min") and row.get("employee_max"):
            lo, hi = row["employee_min"], row["employee_max"]
            if all(re.fullmatch(r"[1-9][0-9]{0,6}", str(n)) for n in (lo, hi)) and int(lo) <= int(hi) <= 5000000:
                employees = f"{lo}+" if str(hi) == "5000000" else f"{lo}–{hi}"
        if headcount_source:
            domain_key = str(row.get("domain") or "").strip().lower()
            disc = discoveries.get(domain_key) if isinstance(discoveries, dict) else None
            evidence = f"{_format_headcount_evidence(headcount_source, disc)} {evidence}".strip()
        if queue_key == "review_role" and review_email and email_status.lower() == "verified":
            evidence = f"[Verified mailbox — role unconfirmed] {evidence}".strip()
        if is_held and "Company cooldown hold from tracker" not in evidence:
            evidence = f"[Company cooldown hold from tracker] {evidence}".strip()
        best_source = str(row.get("best_email_source") or row.get("source_provider") or "").strip()
        if best_source == "none" and not best_email:
            best_source = ""
        if email_status == "unknown" and not best_email and not review_email:
            email_status = ""
        confidence = str(row.get("confidence") or "").strip()
        if queue_key == "review_role" and review_email and email_status.lower() == "verified" and not best_email:
            confidence = "low"
        elif confidence == "none" and not best_email:
            confidence = ""

        prepared.append({
            "job_key": row["job_key"],
            "listing_key": (row["source_table"], str(row["job_id"])),
            "headcount_source": headcount_source,
            "live": "Yes",
            "queue": queue,
            "company_name": row.get("company_name"),
            "title": title,
            "department": row.get("mapped_department") or row.get("department"),
            "location": row.get("location"),
            "employee_count": employees,
            "target_role": target_role,
            "best_email": best_email,
            "best_email_source": best_source if best_email else "",
            "best_contact_name": (
                row.get("best_contact_name") or row.get("primary_name") or ""
                if best_email else ""
            ),
            "best_contact_title": (
                row.get("best_contact_title") or row.get("primary_title") or ""
                if best_email else ""
            ),
            "email_status": email_status,
            "confidence": confidence,
            "best_linkedin_url": (
                row.get("best_linkedin_url") or row.get("primary_linkedin_url") or ""
                if best_email else ""
            ),
            "restricted_label": "Yes" if is_restricted else "No",
            "review_email": review_email,
            "review_name": (
                row.get("review_name") or ("" if best_email else row.get("primary_name")) or ""
                if review_email else ""
            ),
            "review_title": (
                row.get("review_title") or ("" if best_email else row.get("primary_title")) or ""
                if review_email else ""
            ),
            "match_status": match_status,
            "evidence": evidence,
            "job_url": row.get("job_url") or "",
            "published_at": str(row.get("published_at") or "")[:10],
            "domain": str(row.get("domain") or "").strip().lower(),
            "company_linkedin_url": row.get("company_linkedin_url") or "",
            "synced_at": synced_at_iso,
        })

    prepared.sort(key=lambda r: r["job_key"])
    prepared.sort(key=lambda r: r["company_name"].lower() if isinstance(r.get("company_name"), str) else "")
    prepared.sort(key=lambda r: r["published_at"], reverse=True)

    def _subqueue_key(r):
        if r["queue"] == QUEUES["review_role"]:
            return (
                _MATCH_STATUS_ORDER.get(r["match_status"], 2),
                _EMAIL_STATUS_ORDER.get(r["email_status"].lower(), 3),
            )
        if r["queue"] == QUEUES["research"]:
            return (0 if r["headcount_source"] == "conflict" else 1, 0)
        return (0, 0)

    prepared.sort(key=_subqueue_key)
    prepared.sort(key=lambda r: _JOB_QUEUE_ORDER.get(r["queue"], 99))
    return prepared


def map_job_to_sheet_row(row):
    """Map a prepared job outreach row to Zoho Sheet Job Outreach columns."""
    out = {}
    for label, key in JOB_SHEET_COLUMNS:
        val = row.get(key)
        if key in _JOB_URL_FIELDS:
            val = safe_http_url(val)
        out[label] = _sanitize_cell(
            val,
            is_int=(key in _JOB_INT_FIELDS),
            neutralize_formula=(key not in _JOB_URL_FIELDS),
        )
    return out


def _parse_compare_dates(text):
    s = str(text or "").strip()
    if not s:
        return set()
    head = s.split("T", 1)[0].split(" ", 1)[0] if ("T" in s or re.match(r"^\d{4}-\d{2}-\d{2} ", s)) else s
    out = set()
    for fmt in _COMPARE_DATE_FORMATS:
        try:
            out.add(datetime.strptime(head, fmt).date())
        except ValueError:
            continue
    return out


def _norm_compare(value, is_int=False, is_date=False):
    if value is None:
        return ""
    if is_int:
        norm = _sanitize_cell(value, is_int=True, neutralize_formula=False)
        return str(norm)
    text = str(value).strip().replace("\r\n", "\n").replace("\r", "\n")
    if len(text) >= 2 and text[0] == "'" and (
        text[1:].startswith(("\t", "\r")) or text[1:].lstrip().startswith(("=", "+", "-", "@"))
    ):
        text = text[1:]
    if is_date:
        parsed = _parse_compare_dates(text)
        if parsed:
            return parsed
    return text


def _row_changed(mapped_row, existing_rec, columns, int_fields, date_columns, volatile_columns=()):
    for label, key in columns:
        if label in volatile_columns:
            continue
        is_int = key in int_fields
        is_date = label in date_columns
        left = _norm_compare(mapped_row.get(label), is_int=is_int, is_date=is_date)
        right = _norm_compare(existing_rec.get(label), is_int=is_int, is_date=is_date)
        if key == "priority_score":
            try:
                if round(float(left or 0), 2) == round(float(right or 0), 2):
                    continue
            except (TypeError, ValueError):
                pass
        if isinstance(left, set) and isinstance(right, set):
            if left & right:
                continue
            return True
        if left != right:
            return True
    return False


def _job_row_changed(mapped_row, existing_rec):
    return _row_changed(
        mapped_row, existing_rec, JOB_SHEET_COLUMNS, _JOB_INT_FIELDS, _JOB_DATE_COLUMNS, _JOB_VOLATILE_COLUMNS
    )


def load_contacts_from_csv(path):
    """Load contact rows from a local CSV file (for --csv-in testing/dry-run)."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def _mark_synced(db, domains, synced_at_iso, fetch_started_at=None):
    updated = 0
    for chunk in _chunked(domains, SUPABASE_UPDATE_CHUNK):
        def _do_update(c=chunk):
            query = (
                db.table("company_contacts")
                .update({"synced_to_zoho_at": synced_at_iso})
                .in_("domain", c)
            )
            if fetch_started_at:
                query = query.lte("updated_at", fetch_started_at)
            return query.execute()

        resp = retry_call(_do_update)
        data = getattr(resp, "data", None)
        updated += len(data) if isinstance(data, list) else len(chunk)
    return updated


def verify_headers(client, columns=None):
    """Verify Row 1 headers match expected columns in order; blank Row 1 is allowed for new sheets."""
    cols = SHEET_COLUMNS if columns is None else columns
    expected = [label for label, _ in cols]
    raw_headers = (
        client.fetch_headers()
        if columns is None
        else client.fetch_headers(end_column=len(expected))
    )
    actual = [str(h if h is not None else "").strip() for h in (raw_headers or [])]
    if not any(actual):
        return {
            "ok": True,
            "blank": True,
            "expected": expected,
            "actual": [],
            "mismatches": [],
        }

    mismatches = []
    for idx, exp in enumerate(expected, start=1):
        got = actual[idx - 1] if idx - 1 < len(actual) else ""
        if got != exp:
            mismatches.append({"column": idx, "expected": exp, "actual": got})

    if mismatches:
        preview = "; ".join(
            f"col {m['column']} expected {m['expected']!r}"
            for m in mismatches[:5]
        )
        suffix = f" (+{len(mismatches) - 5} more)" if len(mismatches) > 5 else ""
        raise ZohoAPIError(
            f"Zoho Sheet Row 1 header mismatch: {preview}{suffix}"
        )

    return {
        "ok": True,
        "blank": False,
        "expected": expected,
        "actual": actual,
        "mismatches": [],
    }


def is_actionable_contact(row):
    """Return True when a contact row has a non-empty primary email or LinkedIn URL."""
    return bool(
        str(row.get("primary_email") or "").strip()
        or str(row.get("primary_linkedin_url") or "").strip()
    )


def _jobs_worksheet_name(cfg):
    return (cfg.get("ZOHO_JOBS_WORKSHEET_NAME") or DEFAULT_JOBS_WORKSHEET_NAME).strip()


def _contacts_worksheet_name(cfg):
    return (cfg.get("ZOHO_WORKSHEET_NAME") or DEFAULT_WORKSHEET_NAME).strip()


def _priority_worksheet_name(cfg):
    return (cfg.get("ZOHO_PRIORITY_WORKSHEET_NAME") or DEFAULT_PRIORITY_WORKSHEET_NAME).strip()


def _validate_tab_separation(jobs_tab, contacts_tab, priority_tab=None):
    if jobs_tab.casefold() == contacts_tab.casefold():
        raise ValueError(
            f"ZOHO_JOBS_WORKSHEET_NAME ({jobs_tab!r}) must differ from "
            f"ZOHO_WORKSHEET_NAME ({contacts_tab!r}) to keep the Contacts tab intact"
        )
    if priority_tab is not None:
        p_low = priority_tab.casefold()
        if p_low == jobs_tab.casefold() or p_low == contacts_tab.casefold():
            raise ValueError(
                f"ZOHO_PRIORITY_WORKSHEET_NAME ({priority_tab!r}) must differ from "
                f"ZOHO_JOBS_WORKSHEET_NAME ({jobs_tab!r}) and ZOHO_WORKSHEET_NAME ({contacts_tab!r})"
            )


def _profile_rows(rows, discoveries):
    """Profile-only leads stay separate from job ownership and verified mailboxes."""
    for row in rows:
        if row.get("match_status") != "missing_contact":
            continue
        domain = str(row.get("domain") or "").lower()
        for person in ((discoveries or {}).get(domain) or {}).get("profiles", []):
            title = person.get("title") or ""
            role = row.get("target_role")
            department = row.get("mapped_department") or row.get("department") or ""
            if scope_match(title, row.get("location")) is None:
                continue
            if ((role == "founder" and role_category(title) == "founder")
                    or (role == "hiring_manager" and (
                        department_match(title, [department], company=row)
                        or small_company_founder(title, row)
                    ))):
                yield {**row, "primary_name": person["name"], "primary_title": title,
                       "primary_linkedin_url": _clean_linkedin(person["linkedin_url"]),
                       "source_provider": person.get("provider")}


def _prepare_priority_rows(raw_rows, email_statuses=None):
    overlaid = []
    for raw in raw_rows or []:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        best_email = str(row.get("best_email") or row.get("primary_email") or "").strip()
        review_email = str(row.get("review_email") or "").strip()
        email_status = _overlay_review_email_status(row, best_email, review_email, email_statuses)
        row["email_status"] = email_status
        row["primary_email_verified"] = email_status
        if (
            not best_email
            and review_email
            and email_status == "verified"
            and str(row.get("confidence") or "").strip().lower() in {"", "none"}
        ):
            row["confidence"] = "low"
        overlaid.append(row)
    priority_rows = build_priority_queue(overlaid, include_excluded=False)
    formatted = format_priority_zoho_rows(priority_rows, include_excluded=False)
    out = []
    for row in formatted:
        key_norm = _norm_compare(row.get("Priority Key")).lower()
        if key_norm:
            out.append((key_norm, row))
    return out


TRACKER = "Outreach Tracker"
GAPS = "Department Gaps"
VERIFIED = "Verified Leads"
TRACK_FIELDS = ("Priority Key", "Company", "Domain", "Email", "Contact Name", "LinkedIn",
                "First Seen", "First Verified", "Status", "Owner", "Last Contacted", "Next Follow-up")
GAP_FIELDS = ("Gap Key", "Company", "Domain", "Department", "Open Jobs", "Unrestricted Jobs",
              "Reason", "Target Role", "Employees", "Score", "Sample Job")
VERIFIED_FIELDS = ("Email", "Contact Name", "Contact Title", "Company", "Department", "Live Role",
                   "Job URL", "Open Jobs", "LinkedIn", "Evidence", "Source", "First Verified", "Domain")
_VIEW_INT_FIELDS = {
    GAPS: frozenset({"Open Jobs", "Unrestricted Jobs", "Score"}),
    VERIFIED: frozenset({"Open Jobs"}),
}
_VIEW_DATE_COLUMNS = {
    TRACKER: frozenset({"First Seen", "First Verified", "Last Contacted", "Next Follow-up"}),
    VERIFIED: frozenset({"First Verified"}),
}


def _confirmed_jobs(raw, drop_reasons=None):
    """Require role, identity, mailbox and job evidence on the very same live listing."""
    confirmed, disqualified = {}, set()
    drops = drop_reasons if drop_reasons is not None else Counter()
    for row in raw:
        email = str(row.get("best_email") or row.get("review_email") or "").strip().lower()
        if not email:
            continue
        if (any(_is_truthy(row.get(field)) for field in ("outreach_restricted", "restricted", "recipient_restricted"))
                or row.get("email_status") == "invalid" or row.get("headcount_source") == "conflict"):
            disqualified.add(email)
            drops["restricted_or_invalid_or_conflict"] += 1
            continue
        if row.get("match_status") != "matched":
            drops["match_status_not_matched"] += 1
            continue
        if row.get("email_status") != "verified":
            drops["email_not_verified"] += 1
            continue
        if row.get("target_role") not in {"hiring_manager", "founder"}:
            drops["target_role_not_allowed"] += 1
            continue
        if not row.get("domain") or not work_email(row.get("best_email"), row["domain"]):
            drops["bad_work_email"] += 1
            continue
        is_verified_apollo_founder = (
            row.get("target_role") == "founder"
            and str(row.get("best_email_source") or "").strip().lower() == "apollo"
            and row.get("email_status") == "verified"
        )
        if not _looks_like_person_name(
            row.get("best_contact_name"),
            allow_single_token=is_verified_apollo_founder,
        ):
            drops["bad_contact_name"] += 1
            continue
        if not row.get("best_contact_title") or role_category(row["best_contact_title"]) in {"recruiter", "hr"}:
            drops["bad_contact_title"] += 1
            continue
        if not row.get("match_evidence"):
            drops["missing_evidence"] += 1
            continue
        if not row.get("title") or not safe_http_url(row.get("job_url")):
            drops["missing_title_or_url"] += 1
            continue
        confirmed.setdefault(email, []).append(row)
    result = {}
    for email, jobs in confirmed.items():
        if email in disqualified:
            drops["disqualified_email"] += len(jobs)
            continue
        if not _names_compatible({_canonical_name(r["best_contact_name"]) for r in jobs}):
            drops["incompatible_names"] += len(jobs)
            continue
        result[email] = sorted(jobs, key=lambda r: r.get("published_at") or "", reverse=True)
    return result


def _sheet_index(client, sheets, tab, fields):
    original = client.worksheet_name
    try:
        client.worksheet_name = _find_worksheet(sheets, tab) or tab
        if not _find_worksheet(sheets, tab):
            client.create_worksheet(tab)
        hdr = verify_headers(client, [(field, field) for field in fields])
        if hdr["blank"]:
            client.set_headers(list(fields))
            return {}
        return client.fetch_existing_records(fields[0])
    finally:
        client.worksheet_name = original


def _cell_differs(left_val, right_val, *, is_int=False, is_date=False):
    left = _norm_compare(left_val, is_int=is_int, is_date=is_date)
    right = _norm_compare(right_val, is_int=is_int, is_date=is_date)
    if isinstance(left, set) and isinstance(right, set):
        return not bool(left & right)
    return left != right


def _write_view(client, sheets, tab, fields, existing, rows, batch_size, archive=True,
                int_fields=None, date_columns=None):
    """Patch only managed values. Never replace human notes, owners or dates."""
    ints = _VIEW_INT_FIELDS.get(tab, ()) if int_fields is None else int_fields
    dates = _VIEW_DATE_COLUMNS.get(tab, ()) if date_columns is None else date_columns
    original = client.worksheet_name
    try:
        client.worksheet_name = _find_worksheet(sheets, tab) or tab
        additions, updates = [], []
        for key, row in rows.items():
            old = existing.get(key)
            if old is None:
                additions.append(row)
            elif any(_cell_differs(old.get(k), v, is_int=(k in ints), is_date=(k in dates)) for k, v in row.items()):
                updates.append(dict(row, row_index=old["row_index"]))
        if archive:
            for key in existing.keys() - rows.keys():
                old = existing[key]
                if tab == VERIFIED:
                    # Preserve previously found leads intact; only zero out live Open Jobs count.
                    if _norm_compare(old.get("Open Jobs"), is_int=True) != "0":
                        updates.append({"row_index": old["row_index"], "Open Jobs": 0})
                elif _norm_compare(old.get("Open Jobs"), is_int=True) != "0":
                    updates.append({"row_index": old["row_index"], "Open Jobs": 0, "Reason": "Inactive"})
        for chunk in _chunked(additions, batch_size):
            client.add_records(chunk)
        for chunk in _chunked(updates, batch_size):
            client.update_records(chunk)
        if tab == VERIFIED:
            actual = client.fetch_existing_records("Email")
            if not set(rows).issubset(actual) or any(
                _norm_compare(actual[key].get(field)) != _norm_compare(row[field])
                for key, row in rows.items() for field in ("Contact Name", "Company", "Job URL")
            ):
                raise ZohoAPIError("Verified Leads readback did not match the eligible live listings")
        return len(additions) + len(updates)
    finally:
        client.worksheet_name = original


_DNC_STATUSES = frozenset({
    "do not contact", "dnc", "bounced", "bounce", "unsubscribed", "opt out", "opted out",
    "replied", "meeting booked", "meeting", "not interested", "wrong person", "left company",
    "bad email", "invalid email", "rejected",
})


def _holds(records, today):
    blocked, companies = set(), set()
    for rec in records.values():
        status = str(rec.get("Status") or "").strip().casefold().replace("-", " ").replace("_", " ")
        if status in _DNC_STATUSES:
            email = str(rec.get("Email") or "").strip().lower()
            if email:
                blocked.add(email)
            pkey = str(rec.get("Priority Key") or "").strip().lower()
            if pkey:
                blocked.add(pkey)
        raw = str(rec.get("Last Contacted") or "").strip()
        if raw:
            dates = _parse_compare_dates(raw)
            if not dates or max(dates) > today - timedelta(days=7):
                companies.add(str(rec.get("Domain") or "").strip().lower())
    return blocked, companies


def _review_evidence(db, raw, email_statuses):
    """Recover reporting lines and truncated role labels from the same live listing."""
    from contact_enrichment import load_raw_descriptions
    from contact_matching import _jd_lines, _reporting_contacts, listing_title

    review = []
    for row in raw:
        email = row.get("review_email")
        if email and not row.get("best_email"):
            row["email_status"] = _overlay_review_email_status(row, "", email, email_statuses)
            if row["email_status"] == "verified" and not _is_truthy(row.get("outreach_restricted")):
                review.append(row)
    descriptions = load_raw_descriptions(db, review)
    reports = {}
    for row in review:
        ref = row["source_table"], row["job_id"]
        if ref not in reports:
            reports[ref] = _reporting_contacts(_jd_lines(descriptions.get(ref, ""))[0])[1]
        row["reporting_titles"] = reports[ref]
        if row.get("match_status") == "job_lead":
            row["review_title"] = listing_title(row.get("match_evidence") or "", row.get("review_title"))


def _norm_person_name(value):
    return _canonical_name(value)


def _rank_person(row, confirmed_job, fit):
    job = confirmed_job
    if job:
        founder = job["target_role"] == "founder"
        row.update(Tier="A · Verified founder" if founder else "A · Confirmed", Score=100,
                   Reason="Verified founder at a small employer. Vacancy ownership unconfirmed." if founder
                   else "Hiring responsibility documented for the linked opening.")
    elif (fit and row["Email Status"] == "verified" and row["Restricted"] == "No"
          and row["Domain"].lower() == fit[2]["domain"].lower()
          and _names_compatible({_norm_person_name(row["Contact Name"]), _norm_person_name(fit[2]["review_name"])})):
        score, reason, job = fit
        row.update(Tier="B · Inferred decision-maker" if score >= 80 else "C · Inferred influencer",
                   Score=score, Reason=spreadsheet_value(reason))
    elif (row.get("Email Status") == "mx_valid" and row.get("Match Status") == "matched"
          and row.get("Restricted") == "No"):
        row.update(Tier="B · Verify mailbox", Score=50,
                   Reason="Matched role with MX-valid domain. Verify individual mailbox before sending.")
        return
    else:
        row.update(Tier="Research", Score=0, Reason="Check role and listing evidence" if
                   row["Email Status"] == "verified" else "Verify work email and role")
        return
    row["Sample Job Titles"] = spreadsheet_value(job["title"])
    row["Sample Job URL"] = safe_http_url(job["job_url"])
    row["Contact Title"] = spreadsheet_value(job.get("best_contact_title") or job.get("review_title"))
    row["Match Status"] = job["match_status"]


def _sync_workspace(client, sheets, raw, priority, records, batch_size, today):
    blocked, held = _holds(records, today)
    keep, tracker, verified = [], {}, {}
    confirmed_drops = Counter()
    confirmed = _confirmed_jobs(raw, drop_reasons=confirmed_drops)
    # Mark single-office domains from live listings so inferred_fit doesn't penalize local heads.
    locs_by_domain = {}
    for item in raw:
        dom = str(item.get("domain") or "").strip().lower()
        loc = re.sub(r"\s*(?:[-–—]\s*(?:hybrid|remote|onsite|on[- ]site)|\((?:hybrid|remote|onsite|on[- ]site)\))\s*$", "", str(item.get("location") or ""), flags=re.I).strip().lower()
        if dom and loc and loc not in {"remote", "hybrid", "onsite", "on site", "global", "worldwide"}:
            locs_by_domain.setdefault(dom, set()).add(loc)
    # Only treat a 1-location live footprint as single_office for smaller employers (<= 150 people),
    # so a megacorp with 1 scraped listing doesn't receive a spurious local-scope bonus.
    def _small_enough(item):
        for field in ("employee_count", "employee_max"):
            val = _positive_int(item.get(field))
            if val is not None:
                return val <= 150
        return False

    fit_rows = [
        {**item, "single_office": True}
        if len(locs_by_domain.get(str(item.get("domain") or "").strip().lower(), ())) == 1 and _small_enough(item)
        else item
        for item in raw
    ]
    fits = best_fits(fit_rows)
    fresh = 0
    for key, row in priority:
        email = str(row.get("Email") or "").lower()
        if email in blocked or key in blocked:
            continue
        old = records.get(key, {})
        eligible = (email in confirmed and row.get("Email Status") == "verified" and row.get("Match Status") == "matched"
                    and row.get("Restricted") != "Yes")
        first = old.get("First Verified") or (today.isoformat() if eligible else "")
        tracker[key] = {f: row.get(f, "") for f in TRACK_FIELDS[:6]}
        if not old:
            tracker[key]["First Seen"] = today.isoformat()
        if eligible and not old.get("First Verified"):
            tracker[key]["First Verified"] = first
            fresh += 1
        if str(row.get("Domain") or "").lower() in held:
            continue
        _rank_person(
            row,
            confirmed[email][0] if eligible else None,
            fits.get((email, str(row.get("Domain") or "").strip().lower())),
        )
        keep.append((key, row))
        if eligible:
            jobs = confirmed[email]
            job = jobs[0]
            values = (email, job["best_contact_name"], job["best_contact_title"], job.get("company_name"),
                      job.get("mapped_department") or job.get("department"), job["title"],
                      safe_http_url(job["job_url"]), len({(j.get("source_table"), j.get("job_id")) for j in jobs}),
                      _clean_linkedin(job.get("best_linkedin_url")), job["match_evidence"],
                      job.get("best_email_source"), first, job["domain"])
            verified[email] = {field: spreadsheet_value(value) for field, value in zip(VERIFIED_FIELDS, values)}
    gaps = {}
    for gap in build_company_dept_gaps(raw):
        if not gap.get("is_gap") or not gap.get("unrestricted_jobs_count"):
            continue
        dom_key = str(gap.get("domain") or "").strip().lower()
        comp_key = str(gap.get("company_name") or "").strip().lower()
        dept_key = str(gap.get("department") or "").strip().lower()
        if not dom_key and not comp_key:
            continue
        key = f"{dom_key or ('name:' + comp_key)}|{dept_key}"
        urls = gap.get("sample_job_urls") or []
        values = (key, gap["company_name"], gap["domain"], gap["department"], gap["open_jobs_count"],
                  gap["unrestricted_jobs_count"], gap["gap_type"], gap["target_role"], gap["employees_display"],
                  gap["gap_score"], safe_http_url(urls[0]) if urls else "")
        gaps[key] = {k: spreadsheet_value(v) for k, v in zip(GAP_FIELDS, values)}
    keep.sort(key=lambda pair: (pair[1]["Tier"][0], -pair[1]["Score"], pair[1]["Rank"]))
    for rank, (_, row) in enumerate(keep, 1):
        row["Rank"] = rank
    stats = {"tiers": dict(Counter(row["Tier"] for _, row in keep)), "first_verified": fresh, "eligible_verified": len(verified), "department_gaps": len(gaps),
             "held_companies": len(held), "suppressed_or_held": len(priority) - len(keep),
             "confirmed_drop_reasons": dict(confirmed_drops)}
    # Write TRACKER and GAPS before VERIFIED so a VERIFIED readback hiccup cannot block them.
    for tab, fields, rows in ((TRACKER, TRACK_FIELDS, tracker), (GAPS, GAP_FIELDS, gaps),
                              (VERIFIED, VERIFIED_FIELDS, verified)):
        existing = records if tab == TRACKER else _sheet_index(client, sheets, tab, fields)
        _write_view(client, sheets, tab, fields, existing, rows, batch_size, archive=tab != TRACKER)
    return keep, stats


def _sync_priority_tab(client, sheets, priority_tab, priority_mapped, batch_size, allow_stale=True, clear_empty=False, held_domains=()):
    """Fail-soft upsert of deduplicated Priority People tab, preserving human columns."""
    orig_tab = client.worksheet_name
    client.worksheet_name = priority_tab
    held_set = {str(d or "").strip().lower() for d in (held_domains or ()) if str(d or "").strip()}
    try:
        headers = [label for label, _ in PRIORITY_ZOHO_COLUMNS]
        existing_tab = _find_worksheet(sheets, priority_tab)
        if existing_tab is None:
            create_res = client.create_worksheet(priority_tab)
            if isinstance(create_res, dict) and create_res.get("already_exists"):
                matched_name = create_res.get("worksheet_name")
                if matched_name and matched_name != priority_tab:
                    client.worksheet_name = matched_name
                hdr = verify_headers(client, columns=PRIORITY_ZOHO_COLUMNS)
                if hdr["blank"]:
                    client.set_headers(headers)
                    existing_records = {}
                else:
                    existing_records = client.fetch_existing_records("Priority Key")
            else:
                client.set_headers(headers)
                existing_records = {}
        else:
            if existing_tab != priority_tab:
                client.worksheet_name = existing_tab
            hdr = verify_headers(client, columns=PRIORITY_ZOHO_COLUMNS)
            if hdr["blank"]:
                client.set_headers(headers)
                existing_records = {}
            else:
                existing_records = client.fetch_existing_records("Priority Key")

        # Normalize existing keys in case a key was formula-neutralized with leading apostrophe.
        norm_existing = {
            _norm_compare(rec.get("Priority Key") or k).lower(): rec
            for k, rec in existing_records.items()
        }
        to_add = []
        to_update = []
        unchanged = 0
        seen_live = set()
        for key_low, mapped in priority_mapped:
            seen_live.add(key_low)
            existing_rec = norm_existing.get(key_low)
            if existing_rec is None:
                to_add.append(mapped)
            elif _row_changed(
                mapped, existing_rec, PRIORITY_ZOHO_COLUMNS, _PRIORITY_ZOHO_INT_FIELDS,
                _PRIORITY_DATE_COLUMNS, volatile_columns=("Rank",),
            ):
                payload = dict(mapped)
                payload["row_index"] = existing_rec["row_index"]
                to_update.append(payload)
            else:
                unchanged += 1

        if allow_stale and (priority_mapped or clear_empty):
            for key_low, existing_rec in norm_existing.items():
                if key_low in seen_live:
                    continue
                if str(existing_rec.get("Domain") or "").strip().lower() in held_set:
                    unchanged += 1
                    continue
                prev_reason = str(existing_rec.get("Reason") or "").strip()
                prev_jobs = _norm_compare(existing_rec.get("Open Jobs"), is_int=True)
                if prev_jobs == "0" and prev_reason.startswith("Stale"):
                    continue
                raw_key = str(existing_rec.get("Priority Key") or key_low).strip()
                to_update.append({
                    "Priority Key": spreadsheet_value(raw_key),
                    "Rank": "",
                    "Score": 0.0,
                    "Tier": "",
                    "Reason": "Stale — no longer in live queue",
                    "Open Jobs": 0,
                    "row_index": existing_rec["row_index"],
                })

        synced = 0
        for payloads, send_fn in (
            (to_add, client.add_records),
            (to_update, client.update_records),
        ):
            for chunk in _chunked(payloads, batch_size):
                send_fn(chunk)
                synced += len(chunk)

        if clear_empty:
            stored = client.fetch_existing_records("Priority Key")
            live = {_norm_compare(r.get("Priority Key") or k).lower(): r for k, r in stored.items()}
            for key, row in priority_mapped:
                if any(_norm_compare(live.get(key, {}).get(f))
                       != _norm_compare(row[f]) for f in ("Tier", "Sample Job URL")):
                    raise ZohoAPIError("Priority readback mismatch")
        return {
            "priority_rows_added": len(to_add),
            "priority_rows_updated": len(to_update),
            "priority_rows_unchanged": unchanged,
            "priority_rows_synced": synced,
        }
    finally:
        client.worksheet_name = orig_tab


def verify_zoho_setup(client=None, env=None, sleep_fn=time.sleep, target="companies"):
    """Read-only check: OAuth token, workbook/worksheet reachability, and Row 1 headers."""
    cfg = os.environ if env is None else env
    dc, _ = resolve_zoho_hosts(cfg.get("ZOHO_DC") or DEFAULT_DC)
    is_jobs = target == "jobs"
    jobs_tab = _jobs_worksheet_name(cfg)
    contacts_tab = _contacts_worksheet_name(cfg)
    if is_jobs:
        _validate_tab_separation(jobs_tab, contacts_tab)
    worksheet_name = jobs_tab if is_jobs else contacts_tab
    columns = JOB_SHEET_COLUMNS if is_jobs else None

    if client is None:
        missing = _missing_zoho_env(cfg)
        if missing:
            return {
                "ok": False,
                "mode": "verify",
                "target": target,
                "skipped": False,
                "reason": "missing_zoho_credentials",
                "missing": missing,
            }
        client = ZohoSheetClient(
            client_id=cfg["ZOHO_CLIENT_ID"].strip(),
            client_secret=cfg["ZOHO_CLIENT_SECRET"].strip(),
            refresh_token=cfg["ZOHO_REFRESH_TOKEN"].strip(),
            workbook_id=cfg["ZOHO_WORKBOOK_ID"].strip(),
            worksheet_name=worksheet_name,
            dc=dc,
            sleep_fn=sleep_fn,
        )

    client.get_access_token()
    if is_jobs:
        sheets = client.list_worksheets()
        existing_tab = _find_worksheet(sheets, worksheet_name)
        if existing_tab is None:
            return {
                "ok": True,
                "mode": "verify",
                "target": "jobs",
                "skipped": False,
                "dc": dc,
                "worksheet_name": worksheet_name,
                "worksheet_exists": False,
                "blank_sheet": True,
                "headers_checked": 0,
                "token_refreshes": getattr(client, "token_refreshes", 0),
            }
        if existing_tab != worksheet_name:
            client.worksheet_name = existing_tab

    header_check = verify_headers(client, columns=columns)
    result = {
        "ok": True,
        "mode": "verify",
        "skipped": False,
        "dc": dc,
        "worksheet_name": worksheet_name,
        "blank_sheet": header_check["blank"],
        "headers_checked": len(header_check["expected"]),
        "token_refreshes": getattr(client, "token_refreshes", 0),
    }
    if is_jobs:
        result["target"] = "jobs"
        result["worksheet_exists"] = True
    return result


def sync_jobs_to_zoho(
    db=None,
    client=None,
    dry_run=False,
    csv_in=None,
    limit=0,
    batch_size=JOBS_BATCH_SIZE,
    env=None,
    sleep_fn=time.sleep,
    include_priority=False,
    priority_worksheet_name=None,
):
    """Sync live per-job outreach rows from v_job_outreach_contacts to a dedicated Zoho tab.

    Leaves the company Contacts tab untouched and marks removed/expired jobs as Live=No
    instead of deleting rows, preserving any human columns to the right of column AA.
    When include_priority=True, also upserts a deduplicated Priority People companion tab
    fail-soft (errors are recorded in priority_error without impacting Job Outreach).
    """
    cfg = os.environ if env is None else env
    effective_batch_size = min(max(1, int(batch_size or JOBS_BATCH_SIZE)), MAX_BATCH_SIZE)
    dc, _ = resolve_zoho_hosts(cfg.get("ZOHO_DC") or DEFAULT_DC)
    worksheet_name = _jobs_worksheet_name(cfg)
    contacts_tab = _contacts_worksheet_name(cfg)
    priority_tab = (
        (priority_worksheet_name or _priority_worksheet_name(cfg)).strip()
        if include_priority else None
    )
    _validate_tab_separation(worksheet_name, contacts_tab, priority_tab=priority_tab)

    missing = [] if client is not None else _missing_zoho_env(cfg)
    if missing and not (dry_run and csv_in):
        return {
            "skipped": True,
            "target": "jobs",
            "reason": "missing_zoho_credentials",
            "missing": missing,
        }

    discoveries = None
    email_statuses = None
    if csv_in:
        raw_rows = load_contacts_from_csv(csv_in)
    else:
        if db is None:
            db = _create_supabase_client(cfg)
        raw_rows = fetch_live_job_outreach(db)
        live_domains = {
            str(r.get("domain") or "").strip().lower()
            for r in raw_rows if str(r.get("domain") or "").strip()
        }
        discoveries, email_statuses = fetch_company_context(db, domains=live_domains)

    workspace = include_priority and not (csv_in or limit or dry_run) and _is_truthy(cfg.get("ZOHO_OUTREACH_VIEWS"))
    if workspace and not discoveries:
        raise ZohoAPIError("Missing company context for live outreach")
    if workspace and not raw_rows:
        raise ZohoAPIError("Refusing empty workspace refresh")
    sheets = None
    if workspace:
        tabs = [worksheet_name, contacts_tab, priority_tab, TRACKER, VERIFIED, GAPS]
        if len({v.casefold() for v in tabs}) != len(tabs):
            raise ValueError("Outreach worksheet names must be distinct")
        if client is None:
            client = ZohoSheetClient(
                client_id=cfg["ZOHO_CLIENT_ID"].strip(), client_secret=cfg["ZOHO_CLIENT_SECRET"].strip(),
                refresh_token=cfg["ZOHO_REFRESH_TOKEN"].strip(), workbook_id=cfg["ZOHO_WORKBOOK_ID"].strip(),
                worksheet_name=worksheet_name, dc=dc, sleep_fn=sleep_fn)
        sheets = client.list_worksheets()
        records = _sheet_index(client, sheets, TRACKER, TRACK_FIELDS)
        today = datetime.now(timezone.utc).date()
        blocked, held = _holds(records, today)
        for row in raw_rows:
            address = str(row.get("best_email") or row.get("review_email") or "").lower()
            domain = str(row.get("domain") or "").lower()
            name_low = str(row.get("best_contact_name") or row.get("review_name") or "").strip().lower()
            li_low = _clean_linkedin(row.get("best_linkedin_url") or row.get("primary_linkedin_url") or "").lower()
            if (email_statuses.get(domain) or {}).get(address) == "invalid":
                row["email_status"] = "invalid"
            is_dnc = (
                (address and address in blocked)
                or (name_low and f"name:{name_low}|{domain}" in blocked)
                or (li_low and f"linkedin:{li_low}|{domain}" in blocked)
            )
            if is_dnc:
                row["outreach_restricted"] = True
                prev_ev = str(row.get("match_evidence") or "").strip()
                if "Outreach hold from tracker" not in prev_ev:
                    row["match_evidence"] = f"[Outreach hold from tracker] {prev_ev}".strip()
        _review_evidence(db, raw_rows, email_statuses)

    sync_ts = datetime.now(timezone.utc).isoformat()
    prepared = _prepare_job_rows(
        raw_rows, sync_ts, discoveries=discoveries, email_statuses=email_statuses,
        held_domains=held if workspace else (),
    )
    if limit and int(limit) > 0:
        prepared = prepared[: int(limit)]

    queue_counts = dict(sorted(Counter(r["queue"] for r in prepared).items()))
    matched_jobs = len({r["listing_key"] for r in prepared if r["match_status"] == "matched" and r["best_email"]})
    distinct_emails = len({
        r["best_email"].lower() for r in prepared
        if r["match_status"] == "matched" and r["best_email"]
    })
    verified_review_emails = len({
        r["review_email"].lower() for r in prepared
        if r["queue"] == QUEUES["review_role"]
        and r["review_email"]
        and r["email_status"].lower() == "verified"
    })
    conflict_rows = sum(1 for r in prepared if r["headcount_source"] == "conflict")
    restricted_jobs = len({r["listing_key"] for r in prepared if r["restricted_label"] == "Yes"})
    live_mapped = [(r["job_key"].lower(), map_job_to_sheet_row(r)) for r in prepared]

    base_summary = {
        "skipped": False,
        "dry_run": bool(dry_run),
        "target": "jobs",
        "source": "csv" if csv_in else "supabase",
        "dc": dc,
        "worksheet_name": worksheet_name,
        "pending_rows": len(live_mapped),
        "matched_jobs": matched_jobs,
        "distinct_target_emails": distinct_emails,
        "verified_review_emails": verified_review_emails,
        "conflict_rows": conflict_rows,
        "restricted_jobs": restricted_jobs,
        "queue_counts": queue_counts,
        "created_worksheet": False,
        "initialized_headers": False,
        "rows_to_add": 0,
        "rows_to_update": 0,
        "rows_marked_closed": 0,
        "rows_unchanged": 0,
        "rows_synced": 0,
        "rows_failed": 0,
        "batches_succeeded": 0,
        "batches_failed": 0,
        "mass_close_blocked": False,
        "token_refreshes": 0,
        "errors": [],
    }

    priority_input = [*raw_rows, *_profile_rows(raw_rows, discoveries)] if include_priority else []
    priority_mapped = _prepare_priority_rows(priority_input, email_statuses=email_statuses) if include_priority else []
    if include_priority:
        base_summary.update({
            "priority_worksheet_name": priority_tab,
            "priority_rows_pending": len(priority_mapped),
            "priority_rows_added": 0,
            "priority_rows_updated": 0,
            "priority_rows_unchanged": 0,
            "priority_rows_synced": 0,
        })

    if dry_run:
        base_summary["rows_to_add"] = len(live_mapped)
        base_summary["planned_batches"] = (
            math.ceil(len(live_mapped) / effective_batch_size) if live_mapped else 0
        )
        return base_summary

    if client is None:
        client = ZohoSheetClient(
            client_id=cfg["ZOHO_CLIENT_ID"].strip(),
            client_secret=cfg["ZOHO_CLIENT_SECRET"].strip(),
            refresh_token=cfg["ZOHO_REFRESH_TOKEN"].strip(),
            workbook_id=cfg["ZOHO_WORKBOOK_ID"].strip(),
            worksheet_name=worksheet_name,
            dc=dc,
            sleep_fn=sleep_fn,
        )

    expected_headers = [label for label, _ in JOB_SHEET_COLUMNS]
    if sheets is None:
        sheets = client.list_worksheets()
    existing_tab = _find_worksheet(sheets, worksheet_name)
    created_worksheet = False
    initialized_headers = False
    if existing_tab is None:
        create_res = client.create_worksheet(worksheet_name)
        if isinstance(create_res, dict) and create_res.get("already_exists"):
            matched_name = create_res.get("worksheet_name")
            if matched_name and matched_name != worksheet_name:
                client.worksheet_name = matched_name
            hdr = verify_headers(client, columns=JOB_SHEET_COLUMNS)
            if hdr["blank"]:
                client.set_headers(expected_headers)
                initialized_headers = True
                existing_records = {}
            else:
                existing_records = client.fetch_existing_records("Job Key")
        else:
            created_worksheet = True
            client.set_headers(expected_headers)
            initialized_headers = True
            existing_records = {}
    else:
        if existing_tab != worksheet_name:
            client.worksheet_name = existing_tab
        hdr = verify_headers(client, columns=JOB_SHEET_COLUMNS)
        if hdr["blank"]:
            client.set_headers(expected_headers)
            initialized_headers = True
            existing_records = {}
        else:
            existing_records = client.fetch_existing_records("Job Key")

    to_add = []
    to_update = []
    unchanged = 0
    seen_live = set()
    for key_low, mapped in live_mapped:
        seen_live.add(key_low)
        existing_rec = existing_records.get(key_low)
        if existing_rec is None:
            to_add.append(mapped)
        elif _job_row_changed(mapped, existing_rec):
            update_payload = dict(mapped)
            update_payload["row_index"] = existing_rec["row_index"]
            to_update.append(update_payload)
        else:
            unchanged += 1

    to_close = []
    mass_close_blocked = False
    errors = []
    if not limit and not csv_in:
        close_candidates = [
            (key_low, existing_rec)
            for key_low, existing_rec in existing_records.items()
            if key_low not in seen_live
            and str(existing_rec.get("Live") or "").strip().lower() != "no"
        ]
        if not live_mapped and close_candidates:
            mass_close_blocked = True
            errors.append("mass_close_blocked:empty_live_view")
        else:
            for key_low, existing_rec in close_candidates:
                raw_key = str(existing_rec.get("Job Key") or key_low).strip()
                to_close.append({
                    "Job Key": spreadsheet_value(raw_key),
                    "Live": "No",
                    "Synced At": sync_ts,
                    "row_index": existing_rec["row_index"],
                })

    rows_synced = 0
    rows_failed = 0
    batches_succeeded = 0
    batches_failed = 0
    for op_name, payloads, send_fn in (
        ("add", to_add, client.add_records),
        ("update", to_update, client.update_records),
        ("close", to_close, client.update_records),
    ):
        for chunk in _chunked(payloads, effective_batch_size):
            try:
                send_fn(chunk)
            except Exception as exc:
                batches_failed += 1
                rows_failed += len(chunk)
                detail = str(exc) if isinstance(exc, ZohoAPIError) else "unexpected_error"
                errors.append(f"{op_name}:{type(exc).__name__}:{detail}")
                continue
            batches_succeeded += 1
            rows_synced += len(chunk)

    base_summary.update({
        "created_worksheet": created_worksheet,
        "initialized_headers": initialized_headers,
        "rows_to_add": len(to_add),
        "rows_to_update": len(to_update),
        "rows_marked_closed": len(to_close),
        "rows_unchanged": unchanged,
        "rows_synced": rows_synced,
        "rows_failed": rows_failed,
        "batches_succeeded": batches_succeeded,
        "batches_failed": batches_failed,
        "mass_close_blocked": mass_close_blocked,
        "token_refreshes": getattr(client, "token_refreshes", 0),
        "errors": errors,
    })
    if include_priority:
        workspace_ok = not workspace
        if workspace:
            try:
                priority_mapped, stats = _sync_workspace(
                    client, sheets, priority_input, priority_mapped, records, effective_batch_size, today)
                base_summary["outreach"] = stats
                workspace_ok = True
            except Exception as exc:
                base_summary["priority_error"] = type(exc).__name__
                base_summary["errors"].append("outreach_view_sync_failed")
        if workspace_ok:
            try:
                prio_stats = _sync_priority_tab(
                    client,
                    sheets,
                    priority_tab,
                    priority_mapped,
                    effective_batch_size,
                    allow_stale=(not limit and not csv_in),
                    clear_empty=bool(workspace and raw_rows and "outreach" in base_summary),
                    held_domains=held if workspace else (),
                )
                base_summary.update(prio_stats)
                base_summary["token_refreshes"] = getattr(client, "token_refreshes", 0)
            except Exception as exc:
                base_summary["priority_error"] = type(exc).__name__
                if workspace and "outreach_view_sync_failed" not in base_summary["errors"]:
                    base_summary["errors"].append("outreach_view_sync_failed")
    return base_summary


def sync_to_zoho(
    db=None,
    client=None,
    dry_run=False,
    csv_in=None,
    limit=0,
    batch_size=MAX_BATCH_SIZE,
    only_actionable=False,
    env=None,
    sleep_fn=time.sleep,
):
    """Sync unsynced/updated company_contacts to Zoho Sheet and mark only succeeded batches."""
    cfg = os.environ if env is None else env
    effective_batch_size = min(max(1, int(batch_size or MAX_BATCH_SIZE)), MAX_BATCH_SIZE)
    dc, _ = resolve_zoho_hosts(cfg.get("ZOHO_DC") or DEFAULT_DC)
    worksheet_name = _contacts_worksheet_name(cfg)
    _validate_tab_separation(_jobs_worksheet_name(cfg), worksheet_name)

    missing = [] if client is not None else _missing_zoho_env(cfg)
    if missing and not (dry_run and csv_in):
        return {
            "skipped": True,
            "reason": "missing_zoho_credentials",
            "missing": missing,
        }

    fetch_started_at = None
    if csv_in:
        rows = load_contacts_from_csv(csv_in)
    else:
        if db is None:
            db = _create_supabase_client(cfg)
        fetch_started_at = datetime.now(timezone.utc).isoformat()
        rows = fetch_pending_contacts(db)

    rows = _dedupe_rows(rows)
    filtered_non_actionable = 0
    if only_actionable:
        kept = [r for r in rows if is_actionable_contact(r)]
        filtered_non_actionable = len(rows) - len(kept)
        rows = kept
    if limit and int(limit) > 0:
        rows = rows[: int(limit)]

    if dry_run:
        return {
            "skipped": False,
            "dry_run": True,
            "source": "csv" if csv_in else "supabase",
            "dc": dc,
            "worksheet_name": worksheet_name,
            "pending_rows": len(rows),
            "filtered_non_actionable": filtered_non_actionable,
            "rows_to_add": len(rows),
            "rows_to_update": 0,
            "rows_synced": 0,
            "rows_failed": 0,
            "batches_succeeded": 0,
            "batches_failed": 0,
            "planned_batches": math.ceil(len(rows) / effective_batch_size) if rows else 0,
            "token_refreshes": 0,
            "supabase_updated": 0,
            "errors": [],
            "sample_rows": [map_contact_to_sheet_row(r) for r in rows[:5]],
        }

    if not rows:
        return {
            "skipped": False,
            "dry_run": False,
            "source": "csv" if csv_in else "supabase",
            "dc": dc,
            "worksheet_name": worksheet_name,
            "pending_rows": 0,
            "filtered_non_actionable": filtered_non_actionable,
            "rows_to_add": 0,
            "rows_to_update": 0,
            "rows_synced": 0,
            "rows_failed": 0,
            "batches_succeeded": 0,
            "batches_failed": 0,
            "token_refreshes": 0,
            "supabase_updated": 0,
            "errors": [],
        }

    if client is None:
        client = ZohoSheetClient(
            client_id=cfg["ZOHO_CLIENT_ID"].strip(),
            client_secret=cfg["ZOHO_CLIENT_SECRET"].strip(),
            refresh_token=cfg["ZOHO_REFRESH_TOKEN"].strip(),
            workbook_id=cfg["ZOHO_WORKBOOK_ID"].strip(),
            worksheet_name=worksheet_name,
            dc=dc,
            sleep_fn=sleep_fn,
        )

    verify_headers(client)
    existing_index = client.fetch_existing_rows()
    to_add = []
    to_update = []
    for row in rows:
        domain = row["domain"]
        sheet_row = map_contact_to_sheet_row(row)
        if domain in existing_index:
            update_payload = dict(sheet_row)
            update_payload["row_index"] = existing_index[domain]
            to_update.append((domain, update_payload))
        else:
            to_add.append((domain, sheet_row))

    sync_ts = datetime.now(timezone.utc).isoformat()
    rows_synced = 0
    rows_failed = 0
    batches_succeeded = 0
    batches_failed = 0
    supabase_updated = 0
    errors = []

    operations = (
        ("add", to_add, client.add_records),
        ("update", to_update, client.update_records),
    )
    for op_name, items, send_fn in operations:
        for chunk in _chunked(items, effective_batch_size):
            domains = [d for d, _ in chunk]
            payload = [p for _, p in chunk]
            try:
                send_fn(payload)
            except Exception as exc:
                batches_failed += 1
                rows_failed += len(chunk)
                detail = str(exc) if isinstance(exc, ZohoAPIError) else "unexpected_error"
                errors.append(f"{op_name}:{type(exc).__name__}:{detail}")
                continue

            batches_succeeded += 1
            rows_synced += len(chunk)
            if not csv_in and db is not None:
                try:
                    supabase_updated += _mark_synced(
                        db, domains, sync_ts, fetch_started_at=fetch_started_at
                    )
                except Exception as exc:
                    errors.append(f"supabase_mark:{type(exc).__name__}")

    return {
        "skipped": False,
        "dry_run": False,
        "source": "csv" if csv_in else "supabase",
        "dc": dc,
        "worksheet_name": worksheet_name,
        "pending_rows": len(rows),
        "filtered_non_actionable": filtered_non_actionable,
        "rows_to_add": len(to_add),
        "rows_to_update": len(to_update),
        "rows_synced": rows_synced,
        "rows_failed": rows_failed,
        "batches_succeeded": batches_succeeded,
        "batches_failed": batches_failed,
        "token_refreshes": getattr(client, "token_refreshes", 0),
        "supabase_updated": supabase_updated,
        "errors": errors,
    }


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Batch-export enriched contacts or per-job outreach rows to Zoho Sheet Data API v2."
    )
    p.add_argument(
        "--mode",
        choices=("companies", "jobs"),
        default="jobs",
        help="Target worksheet mode: 'jobs' (Job Outreach, default) or 'companies' (legacy Contacts)",
    )
    p.add_argument("--dry-run", action="store_true", help="Never write to Zoho or Supabase")
    p.add_argument(
        "--verify",
        action="store_true",
        help="Read-only check of OAuth token, workbook/tab access, and Row 1 headers",
    )
    p.add_argument(
        "--only-actionable",
        action="store_true",
        help="Sync only company rows with a primary email or LinkedIn URL",
    )
    p.add_argument(
        "--include-sample",
        action="store_true",
        help="Include sample_rows in local dry-run JSON output (never use in public CI)",
    )
    p.add_argument("--csv-in", default="", help="Read rows from a local CSV instead of Supabase")
    p.add_argument("--summary-out", default="", help="Optional path to write summary JSON")
    p.add_argument("--limit", type=int, default=0, help="Max rows to sync (0 = no cap)")
    p.add_argument(
        "--include-priority",
        action="store_true",
        help="Also upsert deduplicated Priority People companion tab when --mode jobs",
    )
    p.add_argument(
        "--batch-size",
        type=int,
        default=0,
        help="Rows per Zoho Sheet API call (max 1000; default 1000 companies, 500 jobs)",
    )
    return p.parse_args(argv)


def _write_summary(path, payload):
    if not path:
        return
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.verify:
            summary = verify_zoho_setup(target=args.mode)
            _write_summary(args.summary_out, summary)
            print(json.dumps(summary, indent=2, sort_keys=True))
            return 0 if summary.get("ok") else 1

        if args.mode == "jobs":
            summary = sync_jobs_to_zoho(
                dry_run=args.dry_run,
                csv_in=args.csv_in or None,
                limit=args.limit,
                batch_size=args.batch_size or JOBS_BATCH_SIZE,
                include_priority=args.include_priority,
            )
        else:
            summary = sync_to_zoho(
                dry_run=args.dry_run,
                csv_in=args.csv_in or None,
                limit=args.limit,
                batch_size=args.batch_size or MAX_BATCH_SIZE,
                only_actionable=args.only_actionable,
            )
            if not args.include_sample:
                summary.pop("sample_rows", None)
    except Exception as exc:
        detail = (
            str(exc)
            if isinstance(exc, (ZohoAPIError, ValueError, FileNotFoundError))
            else "unexpected_error"
        )
        payload = {
            "skipped": False,
            "error": f"{type(exc).__name__}: {detail}",
        }
        if args.verify:
            payload["ok"] = False
            payload["mode"] = "verify"
        _write_summary(args.summary_out, payload)
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 1

    _write_summary(args.summary_out, summary)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 1 if summary.get("batches_failed", 0) > 0 or summary.get("errors") else 0


if __name__ == "__main__":
    sys.exit(main())
