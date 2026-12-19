"""Shared discovery and enrichment checks for regular job boards."""

import asyncio
from datetime import datetime, timezone

from scraper_utils import PageGone, dedupe_by_url, navigate_pending, retry_call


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
                print(
                    f"::warning::Job {job['id']} extraction failed ({type(result).__name__})"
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
