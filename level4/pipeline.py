"""Shared discovery and enrichment checks for regular job boards."""

import asyncio
from collections import Counter
from datetime import date, datetime, timezone
import re

from scraper_utils import (
    ACCESS_ISSUE_REASONS,
    PageGone,
    VALID_POLL_FREQUENCIES,
    VALID_SCRAPE_STATUSES,
    dedupe_by_url,
    apply_poll_holds,
    filter_boards_to_poll,
    navigate_pending,
    retry_call,
    sanitize_log_url,
)

MAX_SKIPPED_ONLY = 3
RETRY_BACKOFF_HOURS = 18
_ATTEMPTED_GRACE_SECONDS = 60
_MAX_FAILURE_SAMPLES = 20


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


def _parse_ts(value) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _is_previously_attempted(job: dict) -> bool:
    created = _parse_ts(job.get("created_at"))
    updated = _parse_ts(job.get("updated_at"))
    if created is None or updated is None:
        return False
    return (updated - created).total_seconds() > _ATTEMPTED_GRACE_SECONDS


def filter_backoff_jobs(rows: list[dict], *, now=None, backoff_hours: int = RETRY_BACKOFF_HOURS) -> list[dict]:
    """Skip pending rows that already failed recently (using existing created_at/updated_at)."""
    if not rows:
        return []
    ref = now or datetime.now(timezone.utc)
    cutoff_seconds = backoff_hours * 3600
    selected = []
    backed_off = 0
    for row in rows:
        if _is_previously_attempted(row):
            updated = _parse_ts(row.get("updated_at"))
            if updated is not None and (ref - updated).total_seconds() < cutoff_seconds:
                backed_off += 1
                continue
        selected.append(row)
    if backed_off:
        print(f"Skipping {backed_off} recently-attempted pending jobs (retry backoff={backoff_hours}h).")
    return selected


def select_pending_jobs(query_factory, limit: int, *, now=None, backoff_hours: int = RETRY_BACKOFF_HOURS) -> list[dict]:
    """Fetch pending jobs without letting stuck rows starve newer or older untouched rows."""
    newest = retry_call(lambda: query_factory().order("id", desc=True).limit(limit).execute()).data or []
    if len(newest) < limit:
        return filter_backoff_jobs(newest, now=now, backoff_hours=backoff_hours)

    oldest_attempt = retry_call(
        lambda: query_factory().order("updated_at", desc=False).order("id", desc=True).limit(limit).execute()
    ).data or []
    merged = {}
    for row in newest + oldest_attempt:
        rid = row.get("id")
        if rid is not None and rid not in merged:
            merged[rid] = row
    eligible = filter_backoff_jobs(list(merged.values()), now=now, backoff_hours=backoff_hours)
    eligible.sort(
        key=lambda r: (
            1 if _is_previously_attempted(r) else 0,
            (_parse_ts(r.get("updated_at")).timestamp() if _is_previously_attempted(r) and _parse_ts(r.get("updated_at")) else 0.0),
            -(r.get("id") or 0),
        )
    )
    return eligible[:limit]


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
        self.skips = Counter()
        self.errors = Counter()
        self._skip_samples = []
        self._error_samples = []

    def _record_sample(self, bucket: list, job: dict, label: str):
        if len(bucket) < _MAX_FAILURE_SAMPLES:
            url = sanitize_log_url(job.get("job_url"))
            suffix = f"({url})" if url else ""
            bucket.append(f"{job.get('id')}:{label}{suffix}")

    async def touch_attempt(self, job: dict):
        """Stamp updated_at on a still-pending row so repeated failures back off and rotate."""
        job_id = job.get("id")
        job_url = job.get("job_url")
        if job_id is None or not job_url:
            return
        values = {"updated_at": datetime.now(timezone.utc).isoformat()}
        try:
            await asyncio.to_thread(
                retry_call,
                lambda: (
                    self.supabase.table("jobs")
                    .update(values)
                    .eq("id", job_id)
                    .eq("job_url", job_url)
                    .eq("is_active", True)
                    .is_("original_description", "null")
                    .execute()
                ),
            )
        except Exception as exc:
            print(f"::warning::Job {job_id} retry-backoff stamp failed ({type(exc).__name__})")

    async def skip(self, job: dict, reason: str, *, detail: str = ""):
        self.skips[reason] += 1
        self._record_sample(self._skip_samples, job, reason)
        url = sanitize_log_url(job.get("job_url"))
        extra = f", {detail}" if detail else ""
        print(f"::warning::Job {job.get('id')} skipped ({reason}, url={url}{extra})")
        await self.touch_attempt(job)

    def _failure_summary(self) -> str:
        parts = []
        if self.skips:
            parts.append("skips: " + ", ".join(f"{k}={v}" for k, v in sorted(self.skips.items())))
        if self.errors:
            parts.append("errors: " + ", ".join(f"{k}={v}" for k, v in sorted(self.errors.items())))
        samples = self._skip_samples + self._error_samples
        if samples:
            parts.append("jobs: " + ", ".join(samples[:_MAX_FAILURE_SAMPLES]))
        return "; ".join(parts)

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
                err_name = type(result).__name__
                self.errors[err_name] += 1
                self._record_sample(self._error_samples, job, err_name)
                detail = _format_worker_error(result)
                suffix = f": {detail}" if detail else ""
                print(
                    f"::warning::Job {job['id']} extraction failed ({err_name}{suffix})"
                )
                await self.touch_attempt(job)

    def finish(self, *, max_skipped_only: int = MAX_SKIPPED_ONLY):
        skipped = sum(self.skips.values())
        error_count = sum(self.errors.values())
        print(
            f"Stage 2 done (updated={self.updated}/{self.total}, closed={self.closed}, "
            f"skipped={skipped}, errors={error_count}, write_failed={self.write_failures})."
        )
        summary = self._failure_summary()
        if summary:
            print(f"Stage 2 failure summary: {summary}")
        if self.write_failures:
            raise RuntimeError(f"{self.write_failures} job updates failed")
        blocked = sum(v for k, v in self.skips.items() if k in ACCESS_ISSUE_REASONS)
        if (
            skipped
            and not self.errors
            and (skipped <= max_skipped_only or skipped == blocked)
            and skipped + self.closed == self.total
        ):
            print(f"::warning::Stage 2 skipped {skipped} unreadable jobs. Keeping them active for retry.")
            return
        if self.total > self.closed and not self.updated:
            detail = f" ({summary})" if summary else ""
            raise RuntimeError(
                f"No descriptions saved for {self.total - self.closed} pending jobs{detail}"
            )
