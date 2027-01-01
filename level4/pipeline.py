"""Shared discovery and enrichment checks for regular job boards."""

import asyncio
from datetime import date, datetime, timezone
import re

from scraper_utils import PageGone, VALID_SCRAPE_STATUSES, dedupe_by_url, navigate_pending, retry_call

VALID_POLL_FREQUENCIES = {"daily", "weekly", "paused"}


def normalize_scrape_rows(scrapes):
    """Ensure rows written to public.scrapes use only {success, empty, failed}."""
    out = []
    for row in scrapes:
        status = row.get("status")
        if status not in VALID_SCRAPE_STATUSES:
            label = "truncated/partial board" if status == "partial" else f"scrape status {status!r}"
            print(
                f"::warning::Mapping {label} to 'failed' "
                f"for ats_website_id={row.get('ats_website_id')} "
                "(public.scrapes allows success/empty/failed)"
            )
            row = {**row, "status": "failed"}
        out.append(row)
    return out


def _iso_date(value, *, allow_timestamp=False, max_date=None):
    raw = str(value or "").strip()
    if not raw:
        return None
    if allow_timestamp:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            dt = None
        if dt is not None:
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc)
            parsed = dt.date()
            return parsed.isoformat() if max_date is None or parsed <= max_date else None
        raw = raw[:10]
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.isoformat() if max_date is None or parsed <= max_date else None


def filter_boards_to_poll(rows, now=None):
    """Respect ats_website.poll_frequency: daily (default), weekly (Mondays UTC), or paused."""
    now = now or datetime.now(timezone.utc)
    weekly_window = now.weekday() == 0
    selected = []
    paused = 0
    off_schedule = 0
    for row in rows:
        raw_freq = row.get("poll_frequency")
        freq = str(raw_freq).strip().lower() if raw_freq not in (None, "") else "daily"
        if freq not in VALID_POLL_FREQUENCIES:
            print(f"::warning::Unknown poll_frequency {freq!r} for board {row.get('id')}; treating as daily.")
            freq = "daily"
        if freq == "paused":
            paused += 1
        elif freq == "weekly" and not weekly_window:
            off_schedule += 1
        else:
            selected.append(row)
    if paused or off_schedule:
        print(f"Skipping {paused} paused and {off_schedule} off-schedule weekly boards (poll_frequency).")
    return selected


def resolve_published_date(extracted, existing, created_at, *, now=None):
    """Prefer valid non-future extracted date, then existing DB value, then UTC discovery date."""
    ref_dt = now or datetime.now(timezone.utc)
    today_utc = (ref_dt.astimezone(timezone.utc) if ref_dt.tzinfo else ref_dt).date()
    return (
        _iso_date(extracted, max_date=today_utc)
        or _iso_date(existing, max_date=today_utc)
        or _iso_date(created_at, allow_timestamp=True, max_date=today_utc)
    )


def _format_worker_error(exc):
    msg = str(exc)
    first_line = next((line.strip() for line in msg.splitlines() if line.strip()), "")
    if not first_line:
        return ""
    # Strip URL query strings/fragments so tokens like Zoho's ?digest=... never leak to CI logs.
    sanitized = re.sub(r"(https?://[^\s?#]+)[?#]\S*", r"\1", first_line)
    return sanitized[:160]


def insert_new_jobs(supabase, jobs):
    """Only retry confirmed rejections. A timed-out INSERT may already have committed."""
    rows = dedupe_by_url(jobs)
    existing = set()

    def stored_urls(urls):
        result = retry_call(
            lambda u=urls: (
                supabase.table("jobs").select("job_url").in_("job_url", u).execute()
            )
        )
        return {row["job_url"] for row in result.data}

    # Keep URL filters short enough for the PostgREST gateway.
    for start in range(0, len(rows), 20):
        existing.update(
            stored_urls([row["job_url"] for row in rows[start : start + 20]])
        )

    def insert(batch):
        try:
            supabase.table("jobs").insert(batch).execute()
            return 0
        except Exception as exc:
            code = str(getattr(exc, "code", ""))
            if not code.startswith(("22", "23")):
                raise
            if len(batch) == 1:
                # A different unique constraint (e.g. the primary key) can also
                # yield 23505. Only ignore it if the intended URL is present.
                url = batch[0]["job_url"]
                if code == "23505" and url in stored_urls([url]):
                    return 0
                print(f"::error::Job insert rejected ({code})")
                return 1
            middle = len(batch) // 2
            return insert(batch[:middle]) + insert(batch[middle:])

    new = [row for row in rows if row["job_url"] not in existing]
    print(f"Inserting {len(new)} new jobs ({len(rows) - len(new)} skipped).")
    return sum(insert(new[i : i + 100]) for i in range(0, len(new), 100))


def check_navigation(response):
    if response is None or response.status >= 400:
        status = response.status if response is not None else "no response"
        raise RuntimeError(f"Navigation failed ({status})")


async def open_pending_job(page, url, timeout):
    response = await navigate_pending(page, url, timeout=timeout, job_detail=True)
    check_navigation(response)


def check_discovery(scrapes):
    """Distinguish a failed crawl from a board with no current vacancies."""
    failed = sum(row["status"] == "failed" for row in scrapes)
    if failed and failed == len(scrapes):
        raise RuntimeError(f"All {failed} job board visits failed")
    if failed:
        print(f"::warning::{failed} of {len(scrapes)} job board visits failed")


class EnrichmentBatch:
    def __init__(self, supabase, total):
        self.supabase = supabase
        self.total = total
        self.updated = 0
        self.closed = 0
        self.write_failures = 0

    async def save(self, job_id, payload):
        values = {k: v for k, v in payload.items() if v is not None and v != ""}
        values["updated_at"] = datetime.now(timezone.utc).isoformat()
        try:
            result = await asyncio.to_thread(
                retry_call,
                lambda: (
                    self.supabase.table("jobs")
                    .update(values)
                    .eq("id", job_id)
                    .execute()
                ),
            )
            # PostgREST can return success with no affected rows.
            if not result.data:
                raise RuntimeError("No job updated")
        except Exception as exc:
            self.write_failures += 1
            print(f"::error::Job {job_id} update failed ({type(exc).__name__})")
        else:
            self.updated += 1

    async def retire(self, job):
        # Do not invalidate a row that another worker has already enriched or corrected.
        values = {
            "is_active": False,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            result = await asyncio.to_thread(
                retry_call,
                lambda: (
                    self.supabase.table("jobs")
                    .update(values)
                    .eq("id", job["id"])
                    .eq("job_url", job["job_url"])
                    .is_("original_description", "null")
                    .execute()
                ),
            )
            if not result.data:
                raise RuntimeError("No pending job updated")
        except Exception as exc:
            self.write_failures += 1
            print(f"::error::Job {job['id']} retirement failed ({type(exc).__name__})")
        else:
            self.closed += 1

    async def run_workers(self, jobs, worker):
        # Allow healthy jobs to finish before the browser closes.
        results = await asyncio.gather(
            *(worker(job) for job in jobs), return_exceptions=True
        )
        for job, result in zip(jobs, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, PageGone):
                await self.retire(job)
            elif isinstance(result, Exception):
                detail = _format_worker_error(result)
                suffix = f": {detail}" if detail else ""
                print(
                    f"::warning::Job {job['id']} extraction failed ({type(result).__name__}{suffix})"
                )

    def finish(self):
        print(
            f"Stage 2 done (updated={self.updated}/{self.total}, closed={self.closed}, write_failed={self.write_failures})."
        )
        if self.write_failures:
            raise RuntimeError(f"{self.write_failures} job updates failed")
        if self.total > self.closed and not self.updated:
            raise RuntimeError(
                f"No descriptions saved for {self.total - self.closed} pending jobs"
            )
