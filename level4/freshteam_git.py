import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import time
import uuid

from dotenv import load_dotenv
from playwright.async_api import async_playwright
from playwright.sync_api import sync_playwright

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scraper_utils import (
    USER_AGENT,
    block_non_essential_resources,
    block_non_essential_resources_async,
    clean_text,
    create_supabase_from_env,
    dedupe_by_url,
    extract_jsonld_jobposting,
    fetch_all_rows,
    html_to_text,
    normalize_job_type,
    parse_posted_date,
    retry_call,
    safe_url,
)

load_dotenv()

SCRAPES_TABLE = "scrapes"
JOBS_TABLE = "jobs"
STAGE2_CONCURRENCY = 5
MAX_PENDING_JOBS = 300
PENDING_DAYS = 90


def save_scrapes_and_jobs(supabase, scrapes: list[dict], jobs: list[dict]) -> int:
    if scrapes:
        retry_call(lambda: supabase.table(SCRAPES_TABLE).upsert(scrapes).execute())
    deduped = dedupe_by_url(jobs)
    if not deduped:
        return 0
    existing = set()
    urls = [j["job_url"] for j in deduped]
    for i in range(0, len(urls), 100):
        batch = urls[i : i + 100]
        res = retry_call(lambda b=batch: supabase.table(JOBS_TABLE).select("job_url").in_("job_url", b).execute())
        existing.update(r["job_url"] for r in res.data if r.get("job_url"))

    new_jobs = [j for j in deduped if j["job_url"] not in existing]
    print(f"Inserting {len(new_jobs)} new jobs ({len(deduped) - len(new_jobs)} skipped).")
    failed = 0
    for i in range(0, len(new_jobs), 100):
        batch = new_jobs[i : i + 100]
        try:
            retry_call(lambda b=batch: supabase.table(JOBS_TABLE).insert(batch).execute())
        except Exception:
            for row in batch:
                try:
                    retry_call(lambda r=row: supabase.table(JOBS_TABLE).insert([r]).execute())
                except Exception as row_exc:
                    if str(getattr(row_exc, "code", "")) == "23505":
                        continue
                    print(f"::error::Insert failed for {row.get('job_url')}: {row_exc}")
                    failed += 1
    return failed


def scrape_site(page, url: str, scrape_uuid: str) -> tuple[list[dict], str]:
    try:
        page.goto(url, timeout=45000, wait_until="domcontentloaded")
        try:
            page.wait_for_selector('div[data-portal-id="jobs_list"]', timeout=15000)
        except Exception:
            return [], "empty"
    except Exception as exc:
        print(f"Error reaching {url}: {exc}")
        return [], "failed"

    jobs = []
    now_iso = datetime.now(timezone.utc).isoformat()
    roles = page.locator("li[data-portal-role]")
    for i in range(roles.count()):
        role = roles.nth(i)
        dept_el = role.locator("div.role-title h5").first
        department = clean_text(dept_el.inner_text()) if dept_el.count() > 0 else ""

        items = role.locator("a.heading")
        for j in range(items.count()):
            job = items.nth(j)
            title_el = job.locator("div.job-title").first
            loc_el = job.locator("div.location-info").first
            title = clean_text(title_el.inner_text()) if title_el.count() > 0 else ""
            # Validate href before urljoin so "NA" never turns into "https://.../NA".
            job_url = safe_url(page.url, job.get_attribute("href"))
            if not title or not job_url:
                continue

            location = None
            job_type = None
            if loc_el.count() > 0:
                parts = [p.strip() for p in (loc_el.inner_text() or "").splitlines() if p.strip()]
                if parts:
                    location = parts[0]
                if len(parts) >= 2:
                    candidate = normalize_job_type(parts[-1])
                    if candidate:
                        job_type = candidate

            jobs.append(
                {
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "scrape_id": scrape_uuid,
                    "title": title,
                    "job_url": job_url,
                    "is_active": True,
                    "published_date": None,
                    "job_type": job_type,
                    "department": department or None,
                    "location": location,
                    "original_description": None,
                }
            )
    return jobs, ("success" if jobs else "empty")


def run_discovery(supabase) -> int:
    start = time.time()
    companies = fetch_all_rows(
        lambda: supabase.table("ats_website").select("id, ats_name, ats_url").order("id")
    )
    ft_companies = [c for c in companies if str(c.get("ats_name") or "").strip().lower() == "freshteam"]
    print(f"Found {len(ft_companies)} Freshteam companies.")

    all_jobs, all_scrapes = [], []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT)
        context.route("**/*", block_non_essential_resources)
        page = context.new_page()
        try:
            for row in ft_companies:
                url = row.get("ats_url")
                if not url:
                    continue
                scrape_uuid = str(uuid.uuid4())
                now_iso = datetime.now(timezone.utc).isoformat()
                jobs, status = scrape_site(page, url, scrape_uuid)
                finish_iso = datetime.now(timezone.utc).isoformat()
                all_scrapes.append(
                    {
                        "id": scrape_uuid,
                        "ats_website_id": row["id"],
                        "status": status,
                        "created_at": now_iso,
                        "updated_at": finish_iso,
                        "finished_at": finish_iso,
                    }
                )
                all_jobs.extend(jobs)
        finally:
            browser.close()

    failed = save_scrapes_and_jobs(supabase, all_scrapes, all_jobs)
    print(f"Stage 1 done in {time.time() - start:.1f}s (discovered={len(all_jobs)}, insert_failed={failed})")
    return failed


def fetch_pending_jobs(supabase) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PENDING_DAYS)).isoformat()
    res = retry_call(
        lambda: supabase.table(JOBS_TABLE)
        .select(
            "id, job_url, location, job_type, department, published_date, "
            "scrapes!inner(ats_website!inner(ats_name))"
        )
        .eq("is_active", True)
        .is_("original_description", "null")
        .gte("created_at", cutoff)
        .ilike("scrapes.ats_website.ats_name", "%freshteam%")
        .order("id", desc=True)
        .limit(MAX_PENDING_JOBS)
        .execute()
    )
    return res.data or []


async def _extract_details(page) -> dict:
    data = {
        "original_description": None,
        "location": None,
        "job_type": None,
        "department": None,
        "published_date": None,
    }
    desc_el = page.locator(".job-details-content.content").first
    if await desc_el.count() > 0:
        data["original_description"] = clean_text(await desc_el.inner_text())

    posting = extract_jsonld_jobposting(await page.content())
    if posting:
        if not data["original_description"] and posting.get("description"):
            data["original_description"] = html_to_text(posting["description"])
        emp = posting.get("employmentType")
        if isinstance(emp, list):
            emp = emp[0] if emp else None
        if emp:
            data["job_type"] = normalize_job_type(str(emp).replace("_", " "))
        if posting.get("datePosted"):
            data["published_date"] = parse_posted_date(posting["datePosted"])

        job_loc = posting.get("jobLocation")
        if isinstance(job_loc, list):
            job_loc = next((x for x in job_loc if isinstance(x, dict)), None)
        addr = job_loc.get("address") if isinstance(job_loc, dict) else None
        if isinstance(addr, dict):
            parts = [addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")]
            loc_str = ", ".join(str(p).strip() for p in parts if p and str(p).strip())
            if loc_str:
                data["location"] = loc_str
    return data


async def run_enrichment(supabase):
    jobs = fetch_pending_jobs(supabase)
    if not jobs:
        print("No pending Freshteam jobs.")
        return
    print(f"Enriching {len(jobs)} Freshteam jobs...")
    sem = asyncio.Semaphore(STAGE2_CONCURRENCY)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", block_non_essential_resources_async)

        async def worker(job):
            url = job.get("job_url")
            if not url or not str(url).startswith("http"):
                return False
            async with sem:
                page = await context.new_page()
                try:
                    await page.goto(url, timeout=45000, wait_until="domcontentloaded")
                    scraped = await _extract_details(page)
                    if not scraped["original_description"]:
                        return False
                    payload = {
                        "original_description": scraped["original_description"],
                        "location": scraped.get("location") or job.get("location"),
                        "job_type": scraped.get("job_type") or job.get("job_type"),
                        "department": scraped.get("department") or job.get("department"),
                        "published_date": scraped.get("published_date") or job.get("published_date"),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                    payload = {k: v for k, v in payload.items() if v is not None and v != ""}
                    await asyncio.to_thread(
                        lambda: retry_call(
                            lambda: supabase.table(JOBS_TABLE).update(payload).eq("id", job["id"]).execute()
                        )
                    )
                    return True
                except Exception as exc:
                    print(f"Failed ID {job['id']}: {exc}")
                    return False
                finally:
                    await page.close()

        try:
            results = await asyncio.gather(*(worker(j) for j in jobs))
        finally:
            await browser.close()
    print(f"Stage 2 done (updated={sum(results)}/{len(jobs)}).")


if __name__ == "__main__":
    client = create_supabase_from_env()
    failures = run_discovery(client)
    asyncio.run(run_enrichment(client))
    if failures:
        raise RuntimeError(f"{failures} Freshteam inserts failed")
