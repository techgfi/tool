"""Shared discovery and enrichment checks for regular job boards."""

import asyncio
from datetime import datetime, timezone

from scraper_utils import retry_call


def check_navigation(response):
    if response is None or response.status >= 400:
        status = response.status if response is not None else "no response"
        raise RuntimeError(f"Navigation failed ({status})")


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

    async def run_workers(self, jobs, worker):
        # Allow healthy jobs to finish before the browser closes.
        results = await asyncio.gather(
            *(worker(job) for job in jobs), return_exceptions=True
        )
        for job, result in zip(jobs, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                print(
                    f"::warning::Job {job['id']} extraction failed ({type(result).__name__})"
                )

    def finish(self):
        print(
            f"Stage 2 done (updated={self.updated}/{self.total}, write_failed={self.write_failures})."
        )
        if self.write_failures:
            raise RuntimeError(f"{self.write_failures} job updates failed")
        if self.total and not self.updated:
            raise RuntimeError(f"No descriptions saved for {self.total} pending jobs")
