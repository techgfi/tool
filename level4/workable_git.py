import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import time
import uuid

from bs4 import BeautifulSoup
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
STAGE2_CONCURRENCY = 10
MAX_LOAD_MORE = 50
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
            retry_call(lambda b=batch: supabase.table(JOBS_TABLE).insert(b).execute())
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
            page.wait_for_selector('li[data-ui="job"]', timeout=15000)
        except Exception:
            return [], "empty"
    except Exception as exc:
        print(f"Error reaching {url}: {exc}")
        return [], "failed"

    try:
        cookie_btn = page.locator(
            'button[data-ui="cookie-consent-accept"], [id*="cookie" i] button, [class*="cookie" i] button'
        ).filter(has_text="Accept").first
        if cookie_btn.count() > 0 and cookie_btn.is_visible():
            cookie_btn.click(timeout=3000)
            page.wait_for_timeout(400)
    except Exception:
        pass

    for _ in range(MAX_LOAD_MORE):
        more = page.locator('button[data-ui="load-more-button"]').first
        if more.count() == 0 or not more.is_visible() or not more.is_enabled():
            break
        before = page.locator('li[data-ui="job"]').count()
        try:
            more.scroll_into_view_if_needed()
            more.click(force=True, timeout=5000)
            page.wait_for_timeout(1500)
        except Exception:
            break
        if page.locator('li[data-ui="job"]').count() <= before:
            break

    jobs_collected = []
    now_iso = datetime.now(timezone.utc).isoformat()
    jobs = page.locator('li[data-ui="job"]')
    for i in range(jobs.count()):
        try:
            job = jobs.nth(i)
            title_el = job.locator('h3[data-ui="job-title"]').first
            link_el = job.locator("a").first
            if title_el.count() == 0 or link_el.count() == 0:
                continue
            title = clean_text(title_el.inner_text())
            job_url = safe_url(page.url, link_el.get_attribute("href"))
            if not title or not job_url:
                continue

            dept_el = job.locator('span[data-ui="job-department"]').first
            type_el = job.locator('span[data-ui="job-type"]').first
            posted_el = job.locator('small[data-ui="job-posted"]').first
            loc_el = job.locator('[data-ui="job-location"]').first

            dept = clean_text(dept_el.inner_text()) if dept_el.count() > 0 else ""
            jtype = clean_text(type_el.inner_text()) if type_el.count() > 0 else ""
            posted_raw = clean_text(posted_el.inner_text()) if posted_el.count() > 0 else ""
            loc = clean_text(loc_el.inner_text()) if loc_el.count() > 0 else ""

            jobs_collected.append(
                {
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "scrape_id": scrape_uuid,
                    "title": title,
                    "job_url": job_url,
                    "is_active": True,
                    "published_date": parse_posted_date(posted_raw, prefer_day_first=False),
                    "job_type": normalize_job_type(jtype) or (jtype or None),
                    "department": dept or None,
                    "location": loc or None,
                    "original_description": None,
                }
            )
        except Exception:
            continue
    return jobs_collected, ("success" if jobs_collected else "empty")


def run_discovery(supabase) -> int:
    start = time.time()
    companies = fetch_all_rows(
        lambda: supabase.table("ats_website").select("id, ats_name, ats_url").order("id")
    )
    wb_companies = [c for c in companies if str(c.get("ats_name") or "").strip().lower() == "workable"]
    print(f"Found {len(wb_companies)} Workable companies.")

    all_jobs, all_scrapes = [], []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT)
        context.route("**/*", block_non_essential_resources)
        page = context.new_page()
        try:
            for row in wb_companies:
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
        .ilike("scrapes.ats_website.ats_name", "%workable%")
        .order("id", desc=True)
        .limit(MAX_PENDING_JOBS)
        .execute()
    )
    return res.data or []


def _extract_details_from_html(html: str) -> dict:
    data = {
        "original_description": None,
        "location": None,
        "job_type": None,
        "department": None,
        "published_date": None,
    }
    soup = BeautifulSoup(html, "html.parser")

    loc_block = soup.select_one('[data-ui="job-location"]')
    if loc_block:
        data["location"] = clean_text(loc_block.get_text(" ", strip=True))
    type_tag = soup.find(attrs={"data-ui": "job-type"})
    if type_tag:
        data["job_type"] = normalize_job_type(type_tag.get_text(strip=True))
    dept_tag = soup.find(attrs={"data-ui": "job-department"})
    if dept_tag:
        data["department"] = clean_text(dept_tag.get_text(strip=True))

    parts = []
    for name in ("job-description", "job-requirements", "job-benefits"):
        sec = soup.find("section", {"data-ui": name})
        if sec:
            text = clean_text(sec.get_text(separator="\n", strip=True))
            if text:
                parts.append(text)
    if parts:
        data["original_description"] = "\n\n".join(parts)

    posting = extract_jsonld_jobposting(html)
    if posting:
        if not data["original_description"] and posting.get("description"):
            data["original_description"] = html_to_text(posting["description"])
        if posting.get("datePosted"):
            data["published_date"] = parse_posted_date(posting["datePosted"])
        if not data["job_type"] and posting.get("employmentType"):
            emp = posting["employmentType"]
            emp = emp[0] if isinstance(emp, list) and emp else emp
            data["job_type"] = normalize_job_type(str(emp).replace("_", " "))

    if not data["location"]:
        meta_loc = soup.find("meta", property="og:locality")
        if meta_loc and meta_loc.get("content"):
            data["location"] = clean_text(meta_loc["content"])
    return data


async def run_enrichment(supabase):
    jobs = fetch_pending_jobs(supabase)
    if not jobs:
        print("No pending Workable jobs.")
        return
    print(f"Enriching {len(jobs)} Workable jobs...")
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
                    try:
                        await page.wait_for_selector('section[data-ui="job-description"]', timeout=12000)
                    except Exception:
                        pass
                    scraped = _extract_details_from_html(await page.content())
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
        raise RuntimeError(f"{failures} Workable inserts failed")
