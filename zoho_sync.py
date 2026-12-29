"""Batch-export enriched company contacts from Supabase to Zoho Sheet Data API v2."""

import argparse
import csv
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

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
_SUPABASE_SELECT_FIELDS = ",".join(
    dict.fromkeys([src for _, src in SHEET_COLUMNS] + ["synced_to_zoho_at"])
)

DEFAULT_WORKSHEET_NAME = "Contacts"
DEFAULT_DC = "in"
MAX_BATCH_SIZE = 1000
SUPABASE_PAGE_SIZE = 1000
SUPABASE_UPDATE_CHUNK = 100
DEFAULT_MIN_INTERVAL_SEC = 0.6  # <= 100 req/min, safely under Zoho's 120 req/min cap.
DEFAULT_MAX_RETRIES = 3
DEFAULT_TIMEOUT_SEC = 30
TOKEN_EXPIRY_SKEW_SEC = 60
RETRY_STATUSES = {429, 500, 502, 503, 504}
INVALID_TOKEN_CODES = {"2401", "2402"}
AUTH_ERROR_CODES = {"2401", "2402", "2403", "2404"}
MAX_TOKEN_REFRESHES_PER_RUN = 2  # Zoho throttles refresh_token calls to 10 / 10 min.

_REQUIRED_ZOHO_ENV = (
    "ZOHO_CLIENT_ID",
    "ZOHO_CLIENT_SECRET",
    "ZOHO_REFRESH_TOKEN",
    "ZOHO_WORKBOOK_ID",
)


class ZohoAPIError(RuntimeError):
    """Non-secret error raised for Zoho OAuth or Sheet Data API v2 failures."""

    def __init__(self, message, status_code=None, error_code=None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = str(error_code) if error_code is not None else None


def resolve_zoho_hosts(dc):
    norm = (dc or DEFAULT_DC).strip().lower()
    if norm not in ZOHO_DC_HOSTS:
        supported = ", ".join(sorted(ZOHO_DC_HOSTS))
        raise ValueError(f"Unsupported ZOHO_DC {norm!r}; expected one of: {supported}")
    return norm, ZOHO_DC_HOSTS[norm]


def _parse_ts(value):
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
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
        try:
            return int(text)
        except ValueError:
            try:
                fval = float(text)
                if fval.is_integer():
                    return int(fval)
            except ValueError:
                pass
            return text
    text = str(value).strip()
    if neutralize_formula and text.startswith("="):
        return f"'{text}"
    return text


def map_contact_to_sheet_row(row):
    """Map a company_contacts dict or CSV row to leadership-readable Zoho Sheet columns."""
    out = {}
    for label, key in SHEET_COLUMNS:
        out[label] = _sanitize_cell(
            row.get(key),
            is_int=(key in _INT_FIELDS),
            neutralize_formula=(key != "domain"),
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
                resp = self.session.post(url, data=payload, timeout=self.timeout)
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
                err_code = self._scrub(data.get("error") or data.get("error_description") or f"http_{status}")
                raise ZohoAPIError(
                    f"Zoho OAuth failed (status={status}, error={err_code})",
                    status_code=status,
                    error_code=data.get("error"),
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

    def _sheet_request(self, http_method, api_method, params=None, form_data=None):
        """Send a paced, retried Zoho Sheet API v2 call with single 401 token refresh."""
        url = f"{self.sheet_host}/api/v2/{quote(self.workbook_id, safe='')}?method={quote(api_method, safe='')}"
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
                    resp = self.session.get(url, params=params, headers=headers, timeout=self.timeout)
                else:
                    resp = self.session.post(url, data=form_data, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt < self.max_retries:
                    self._sleep(min(2.0 ** attempt, 30.0))
                    attempt += 1
                    continue
                raise ZohoAPIError(
                    f"Zoho Sheet {api_method} network error ({type(exc).__name__})"
                ) from None

            status = getattr(resp, "status_code", 0)
            data = _safe_json(resp)
            error_code = str(data.get("error_code")) if data.get("error_code") is not None else None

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
                    error_code=error_code,
                )

            if status in RETRY_STATUSES:
                if attempt < self.max_retries:
                    delay = _parse_retry_after(getattr(resp, "headers", None), 2.0 ** attempt)
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise ZohoAPIError(
                    f"Zoho Sheet {api_method} failed with HTTP {status}",
                    status_code=status,
                    error_code=error_code,
                )

            if status >= 400 or data.get("status") == "failure" or error_code is not None:
                msg = self._scrub(data.get("error_message") or data.get("message") or "")
                suffix = f": {msg}" if msg else ""
                raise ZohoAPIError(
                    f"Zoho Sheet {api_method} error (status={status}, code={error_code}){suffix}",
                    status_code=status,
                    error_code=error_code,
                )

            if data.get("status") not in (None, "success"):
                raise ZohoAPIError(
                    f"Zoho Sheet {api_method} unexpected status={self._scrub(data.get('status'))}",
                    status_code=status,
                    error_code=error_code,
                )
            return data

    def fetch_headers(self):
        """Return Row 1 header values (1..len(SHEET_COLUMNS)), or [] when Row 1 is blank."""
        try:
            data = self._sheet_request(
                "GET",
                "range.content.get",
                params={
                    "worksheet_name": self.worksheet_name,
                    "start_row": "1",
                    "end_row": "1",
                    "start_column": "1",
                    "end_column": str(len(SHEET_COLUMNS)),
                },
            )
        except ZohoAPIError as exc:
            msg = str(exc).lower()
            if (
                exc.status_code in (401, 403, 404)
                or (exc.error_code in AUTH_ERROR_CODES)
                or ("worksheet" in msg and "not found" in msg)
            ):
                raise
            if any(hint in msg for hint in ("no record", "empty", "no data", "no content", "blank")):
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

    def fetch_existing_rows(self):
        """Return mapping of lowercased Domain -> 1-based row_index across all pages."""
        index = {}
        seen_row_indices = set()
        start_index = 1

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
                msg = str(exc).lower()
                if (
                    exc.status_code in (401, 403, 404)
                    or (exc.error_code in AUTH_ERROR_CODES)
                    or ("worksheet" in msg and "not found" in msg)
                ):
                    raise
                if any(hint in msg for hint in ("no record", "empty", "no data", "no header")):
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

                dom = str(rec.get("Domain") or rec.get("domain") or "").strip().lower()
                if dom and row_idx is not None:
                    index[dom] = row_idx

            if len(records) < MAX_BATCH_SIZE or new_rows_seen == 0:
                break
            start_index += len(records)

        return index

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
    url = str(env.get("SUPABASE_URL") or "").strip()
    key = str(env.get("SUPABASE_KEY") or "").strip()
    if not url or not key:
        raise ValueError("Missing SUPABASE_URL or SUPABASE_KEY")
    from supabase import create_client

    return create_client(url, key)


def fetch_pending_contacts(db, page_size=SUPABASE_PAGE_SIZE):
    """Fetch company_contacts rows where synced_to_zoho_at IS NULL or updated_at > synced_to_zoho_at."""
    all_rows = []
    offset = 0
    while True:
        resp = (
            db.table("company_contacts")
            .select(_SUPABASE_SELECT_FIELDS)
            .order("updated_at")
            .order("domain")
            .range(offset, offset + page_size - 1)
            .execute()
        )
        batch = getattr(resp, "data", None) or []
        all_rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return [row for row in all_rows if needs_zoho_sync(row)]


def load_contacts_from_csv(path):
    """Load contact rows from a local CSV file (for --csv-in testing/dry-run)."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def _mark_synced(db, domains, synced_at_iso):
    updated = 0
    for chunk in _chunked(domains, SUPABASE_UPDATE_CHUNK):
        (
            db.table("company_contacts")
            .update({"synced_to_zoho_at": synced_at_iso})
            .in_("domain", chunk)
            .execute()
        )
        updated += len(chunk)
    return updated


def verify_headers(client):
    """Verify Row 1 headers match SHEET_COLUMNS in order; blank Row 1 is allowed for new sheets."""
    expected = [label for label, _ in SHEET_COLUMNS]
    raw_headers = client.fetch_headers()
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
            f"col {m['column']} expected {m['expected']!r}, got {m['actual']!r}"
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


def verify_zoho_setup(client=None, env=None, sleep_fn=time.sleep):
    """Read-only check: OAuth token, workbook/worksheet reachability, and Row 1 headers."""
    cfg = os.environ if env is None else env
    dc, _ = resolve_zoho_hosts(cfg.get("ZOHO_DC") or DEFAULT_DC)
    worksheet_name = (cfg.get("ZOHO_WORKSHEET_NAME") or DEFAULT_WORKSHEET_NAME).strip()

    if client is None:
        missing = _missing_zoho_env(cfg)
        if missing:
            return {
                "ok": False,
                "mode": "verify",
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
    header_check = verify_headers(client)
    return {
        "ok": True,
        "mode": "verify",
        "skipped": False,
        "dc": dc,
        "worksheet_name": worksheet_name,
        "blank_sheet": header_check["blank"],
        "headers_checked": len(header_check["expected"]),
        "token_refreshes": getattr(client, "token_refreshes", 0),
    }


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
    worksheet_name = (cfg.get("ZOHO_WORKSHEET_NAME") or DEFAULT_WORKSHEET_NAME).strip()

    missing = [] if client is not None else _missing_zoho_env(cfg)
    if missing and not (dry_run and csv_in):
        return {
            "skipped": True,
            "reason": "missing_zoho_credentials",
            "missing": missing,
        }

    if csv_in:
        rows = load_contacts_from_csv(csv_in)
    else:
        if db is None:
            db = _create_supabase_client(cfg)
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
                    supabase_updated += _mark_synced(db, domains, sync_ts)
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
        description="Batch-export enriched company contacts to Zoho Sheet Data API v2."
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
        help="Sync only rows with a primary email or LinkedIn URL",
    )
    p.add_argument("--csv-in", default="", help="Read contacts from a local CSV instead of Supabase")
    p.add_argument("--limit", type=int, default=0, help="Max pending domains to sync (0 = no cap)")
    p.add_argument(
        "--batch-size",
        type=int,
        default=MAX_BATCH_SIZE,
        help="Rows per Zoho Sheet API call (max 1000)",
    )
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.verify:
            summary = verify_zoho_setup()
            print(json.dumps(summary, indent=2, sort_keys=True))
            return 0 if summary.get("ok") else 1

        summary = sync_to_zoho(
            dry_run=args.dry_run,
            csv_in=args.csv_in or None,
            limit=args.limit,
            batch_size=args.batch_size,
            only_actionable=args.only_actionable,
        )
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
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 1

    print(json.dumps(summary, indent=2, sort_keys=True))
    return 1 if summary.get("batches_failed", 0) > 0 or summary.get("errors") else 0


if __name__ == "__main__":
    sys.exit(main())
