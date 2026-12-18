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
    fetch_all_rows,
    normalize_job_type,
    parse_experience_range,
    parse_posted_date,
    retry_call,
    safe_url,
)

load_dotenv()

SCRAPES_TABLE = "scrapes"
JOBS_TABLE = "jobs"
MAX_CONCURRENT_PAGES = 10
MAX_LOAD_MORE = 50
MAX_TABLE_PAGES = 50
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
    for i in range(0, len(urls), 40):
        batch = urls[i : i + 40]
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


def _safe_inner(locator) -> str:
    try:
        return clean_text(locator.first.inner_text()) if locator.count() > 0 else ""
    except Exception:
        return ""


def _safe_attr(locator, attr: str) -> str | None:
    try:
        return locator.first.get_attribute(attr) if locator.count() > 0 else None
    except Exception:
        return None


def scrape_site(page, url: str, scrape_uuid: str) -> tuple[list[dict], str]:
    try:
        page.goto(url, timeout=45000, wait_until="domcontentloaded")
        try:
            page.wait_for_function(
                "() => !!document.querySelector('ui-job-tile') || !!document.querySelector('table.db-table-one tbody tr')",
                timeout=20000,
            )
        except Exception:
            return [], "empty"
    except Exception as exc:
        print(f"Error reaching {url}: {exc}")
        return [], "failed"

    jobs_collected = []
    now_iso = datetime.now(timezone.utc).isoformat()

    if page.locator("ui-job-tile").count() > 0:
        for _ in range(MAX_LOAD_MORE):
            load_more = page.locator('xpath=//span[normalize-space()="Load More Jobs"]').first
            if load_more.count() == 0 or not load_more.is_visible():
                break
            before = page.locator("ui-job-tile").count()
            try:
                load_more.scroll_into_view_if_needed()
                load_more.click(timeout=5000)
                page.wait_for_timeout(1500)
            except Exception:
                break
            if page.locator("ui-job-tile").count() <= before:
                break

        cards = page.locator("ui-job-tile")
        for i in range(cards.count()):
            card = cards.nth(i)
            title = _safe_inner(card.locator(".job-title"))
            job_url = safe_url(page.url, _safe_attr(card.locator("a.action-btn"), "href"))
            if not title or not job_url:
                continue
            dept = _safe_inner(card.locator('img[src*="department"] >> xpath=following-sibling::span'))
            jobs_collected.append(
                {
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "scrape_id": scrape_uuid,
                    "title": title,
                    "job_url": job_url,
                    "is_active": True,
                    "department": dept or None,
                    "location": None,
                    "job_type": None,
                    "published_date": None,
                    "min_exp": None,
                    "max_exp": None,
                    "original_description": None,
                }
            )
    elif page.locator("table.db-table-one").count() > 0:
        seen_signatures = set()
        for _ in range(MAX_TABLE_PAGES):
            rows = page.locator("table.db-table-one tbody tr")
            count = rows.count()
            if count == 0:
                break
            page_sig = _safe_inner(rows.first)
            if page_sig in seen_signatures:
                break
            seen_signatures.add(page_sig)

            for i in range(count):
                row = rows.nth(i)
                title_el = row.locator('td[data-th="Job title"] a')
                title = _safe_inner(title_el)
                job_url = safe_url(page.url, _safe_attr(title_el, "href"))
                if not title or not job_url:
                    continue
                dept = _safe_inner(row.locator('td[data-th="Home Team"] span'))
                loc = _safe_inner(row.locator('td[data-th="Location"] span'))
                emp_type = _safe_inner(row.locator('td[data-th="Employee Type"] span'))
                posted_raw = _safe_inner(row.locator('td[data-th="Job posted on"] span'))
                jobs_collected.append(
                    {
                        "created_at": now_iso,
                        "updated_at": now_iso,
                        "scrape_id": scrape_uuid,
                        "title": title,
                        "job_url": job_url,
                        "is_active": True,
                        "published_date": parse_posted_date(posted_raw),
                        "job_type": normalize_job_type(emp_type) or (emp_type or None),
                        "department": dept or None,
                        "location": loc or None,
                        "min_exp": None,
                        "max_exp": None,
                        "original_description": None,
                    }
                )

            next_btn = page.locator("li.pagination-next:not(.disabled) a").first
            if next_btn.count() == 0 or not next_btn.is_visible():
                break
            try:
                next_btn.click(timeout=5000)
                page.wait_for_timeout(2000)
            except Exception:
                break

    return jobs_collected, ("success" if jobs_collected else "empty")


def run_discovery(supabase) -> int:
    start = time.time()
    companies = fetch_all_rows(
        lambda: supabase.table("ats_website").select("id, ats_name, ats_url").order("id")
    )
    db_companies = [c for c in companies if str(c.get("ats_name") or "").strip().lower() == "darwinbox"]
    print(f"Found {len(db_companies)} Darwinbox companies.")

    all_jobs, all_scrapes = [], []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT)
        context.route("**/*", block_non_essential_resources)
        page = context.new_page()
        try:
            for row in db_companies:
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
        .ilike("scrapes.ats_website.ats_name", "%darwinbox%")
        .order("id", desc=True)
        .limit(MAX_PENDING_JOBS)
        .execute()
    )
    return res.data or []


async def extract_details_async(page) -> dict:
    data = {
        "original_description": None,
        "location": None,
        "job_type": None,
        "department": None,
        "experience_text": None,
        "published_raw": None,
    }
    for selector in (".jd-container", ".job-summary", ".jd", ".job-description"):
        loc = page.locator(selector).first
        if await loc.count() > 0:
            text = clean_text(await loc.inner_text())
            if len(text) > 50:
                data["original_description"] = text
                break

    def apply_pair(label: str, val: str):
        if not val:
            return
        if "location" in label and not data["location"]:
            data["location"] = val
        elif ("employee type" in label or "employment type" in label or "job type" in label or label == "type") and not data["job_type"]:
            data["job_type"] = val
        elif ("department" in label or "function" in label) and not data["department"]:
            data["department"] = val
        elif "experience" in label and not data["experience_text"]:
            data["experience_text"] = val
        # Never treat "updated date" as published_date, or stale edited jobs bypass the 90-day cutoff.
        elif ("job posted on" in label or "posted date" in label or "date posted" in label) and not data["published_raw"]:
            data["published_raw"] = val

    snapshot_items = page.locator(".section.mobile-section .grid-item")
    for i in range(await snapshot_items.count()):
        item = snapshot_items.nth(i)
        lbl_loc = item.locator(".label").first
        val_loc = item.locator(".value").first
        if await lbl_loc.count() == 0 or await val_loc.count() == 0:
            continue
        apply_pair(clean_text(await lbl_loc.inner_text()).lower(), clean_text(await val_loc.inner_text()))

    details = page.locator(".job-details .job-details-item")
    for i in range(await details.count()):
        item = details.nth(i)
        lbl_loc = item.locator("label").first
        val_loc = item.locator("p").first
        if await lbl_loc.count() == 0 or await val_loc.count() == 0:
            continue
        apply_pair(clean_text(await lbl_loc.inner_text()).lower(), clean_text(await val_loc.inner_text()))

    if not data["experience_text"]:
        exp_item = page.locator(".job-details-item.experience-range p").first
        if await exp_item.count() > 0:
            data["experience_text"] = clean_text(await exp_item.inner_text()) or None
    return data


async def run_enrichment(supabase):
    jobs = fetch_pending_jobs(supabase)
    if not jobs:
        print("No pending Darwinbox jobs.")
        return
    print(f"Enriching {len(jobs)} Darwinbox jobs...")
    sem = asyncio.Semaphore(MAX_CONCURRENT_PAGES)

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
                    await page.goto(url, timeout=35000, wait_until="domcontentloaded")
                    try:
                        await page.wait_for_selector(
                            ".jd-container, .job-summary, .jd, .job-description", timeout=15000
                        )
                    except Exception:
                        try:
                            await page.wait_for_selector(".job-details, .section.mobile-section", timeout=5000)
                            await page.wait_for_timeout(1000)
                        except Exception:
                            return False
                    scraped = await extract_details_async(page)
                    if not scraped["original_description"]:
                        return False

                    min_exp, max_exp = parse_experience_range(scraped["experience_text"])
                    posted = parse_posted_date(scraped["published_raw"])
                    payload = {
                        "original_description": scraped["original_description"],
                        "location": scraped.get("location") or job.get("location"),
                        "job_type": normalize_job_type(scraped.get("job_type")) or scraped.get("job_type") or job.get("job_type"),
                        "department": scraped.get("department") or job.get("department"),
                        "published_date": posted or job.get("published_date"),
                        "min_exp": min_exp,
                        "max_exp": max_exp,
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
        raise RuntimeError(f"{failures} Darwinbox inserts failed")
