import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sys
import time
import uuid

from dotenv import load_dotenv
from playwright.async_api import async_playwright
from playwright.sync_api import sync_playwright

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from level4.pipeline import (
    EnrichmentBatch,
    check_discovery,
    check_navigation,
    apply_poll_holds,
    filter_boards_to_poll,
    insert_new_jobs,
    open_pending_job,
    resolve_published_date,
    select_pending_jobs,
)
from scraper_utils import (
    USER_AGENT,
    block_non_essential_resources,
    block_non_essential_resources_async,
    clean_text,
    create_supabase_from_env,
    extract_jsonld_jobposting,
    fetch_all_rows,
    inspect_page_issue,
    inspect_page_issue_async,
    normalize_job_type,
    parse_experience_range,
    parse_posted_date,
    retry_call,
    safe_url,
    sanitize_log_url,
)

load_dotenv()

SCRAPES_TABLE = "scrapes"
JOBS_TABLE = "jobs"
MAX_CONCURRENT_PAGES = 5
MAX_PENDING_JOBS = 300
PENDING_DAYS = 90

JOB_CARD_SELECTOR = "a.kh-card, a.kh-job-card, a.card.job-card, a[href*='jobdetails']"
DESC_SELECTORS = (
    ".job-description-container",
    ".job-description",
    "quill-view-html",
    "quill-view",
    ".ql-editor",
    "div[class*='description']",
)


def _looks_like_experience(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    return bool(
        re.search(r"\b(?:years?|yrs?|months?|exp|experience|fresher)\b", t, re.IGNORECASE)
        or re.fullmatch(r"\d+\s*(?:[-–—]|to)\s*\d+\+?", t, re.IGNORECASE)
        or re.fullmatch(r"\d+\+", t)
    )


def save_to_supabase(supabase, scrapes_data: list[dict], jobs_data: list[dict]) -> int:
    if scrapes_data:
        retry_call(lambda: supabase.table(SCRAPES_TABLE).upsert(scrapes_data).execute())

    return insert_new_jobs(supabase, jobs_data)


def scrape_keka_jobs(page, url: str, scrape_uuid: str) -> tuple[list[dict], str]:
    try:
        check_navigation(page.goto(url, timeout=30000, wait_until="domcontentloaded"))
        try:
            page.wait_for_selector(JOB_CARD_SELECTOR, timeout=15000)
        except Exception:
            reason, title = inspect_page_issue(page, board=True)
            if reason == "empty":
                return [], "empty"
            print(f"::warning::Keka board failed ({reason}, title={title!r}): {url}")
            return [], "failed"
    except Exception as exc:
        print(f"Error reaching {url}: {exc}")
        return [], "failed"

    jobs = []
    now_iso = datetime.now(timezone.utc).isoformat()
    for card in page.query_selector_all(JOB_CARD_SELECTOR):
        try:
            job_url = safe_url(page.url, card.get_attribute("href"))
            title_el = card.query_selector("h4.kh-job-title, h3.job-title")
            title = clean_text(title_el.inner_text()) if title_el else ""
            if not job_url or not title:
                continue

            posted_el = card.query_selector("small, span.text-secondary")
            posted_raw = clean_text(posted_el.inner_text()) if posted_el else ""
            type_el = card.query_selector(".job-type, .type")
            job_type = clean_text(type_el.inner_text()) if type_el else ""
            location = None
            for loc_el in card.query_selector_all("span.font-large"):
                raw_loc = clean_text(loc_el.inner_text())
                if raw_loc and not _looks_like_experience(raw_loc):
                    location = raw_loc
                    break

            jobs.append(
                {
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "scrape_id": scrape_uuid,
                    "title": title,
                    "job_url": job_url,
                    "is_active": True,
                    "published_date": parse_posted_date(posted_raw),
                    "job_type": normalize_job_type(job_type) or (job_type or None),
                    "department": None,
                    "original_description": None,
                    "internal_slug": None,
                    "min_exp": None,
                    "max_exp": None,
                    "location": location,
                }
            )
        except Exception:
            continue
    return jobs, ("success" if jobs else "empty")


def run_stage_1_discovery(supabase) -> int:
    start = time.time()
    companies = fetch_all_rows(
        lambda: supabase.table("ats_website").select("id, ats_name, ats_url, poll_frequency").order("id")
    )
    companies = apply_poll_holds(supabase, companies, "jobs")
    keka_companies = filter_boards_to_poll(
        [c for c in companies if str(c.get("ats_name") or "").strip().lower() == "keka"]
    )
    print(f"Found {len(keka_companies)} Keka companies.")
    if not keka_companies:
        return 0

    all_jobs, all_scrapes = [], []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT)
        context.route("**/*", block_non_essential_resources)
        page = context.new_page()
        try:
            for row in keka_companies:
                url = row.get("ats_url")
                if not url:
                    continue
                scrape_uuid = str(uuid.uuid4())
                now_iso = datetime.now(timezone.utc).isoformat()
                jobs, status = scrape_keka_jobs(page, url, scrape_uuid)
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

    failed = save_to_supabase(supabase, all_scrapes, all_jobs)
    check_discovery(all_scrapes)
    print(f"Stage 1 done in {time.time() - start:.1f}s (discovered={len(all_jobs)}, insert_failed={failed})")
    return failed


def fetch_pending_jobs(supabase) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PENDING_DAYS)).isoformat()
    return select_pending_jobs(
        lambda: supabase.table(JOBS_TABLE)
        .select(
            "id, job_url, location, department, published_date, created_at, updated_at, "
            "scrapes!inner(ats_website!inner(ats_name))"
        )
        .eq("is_active", True)
        .is_("original_description", "null")
        .gte("created_at", cutoff)
        .ilike("scrapes.ats_website.ats_name", "%keka%"),
        MAX_PENDING_JOBS,
    )


async def scrape_job_async(batch: EnrichmentBatch, context, row: dict, semaphore: asyncio.Semaphore):
    job_url = row.get("job_url")
    job_id = row.get("id")
    if not job_url or not str(job_url).startswith("http"):
        await batch.skip(row, "invalid_url")
        return

    async with semaphore:
        page = await context.new_page()
        try:
            await open_pending_job(page, job_url, timeout=30000)
            try:
                await page.wait_for_selector(
                    ".job-description-container, .job-description, quill-view-html", timeout=15000
                )
            except Exception:
                try:
                    await page.wait_for_selector(
                        "span.ki-user-tie, span.ki-location, span.ki-briefcase", timeout=5000
                    )
                    await page.wait_for_timeout(800)
                except Exception:
                    reason, title = await inspect_page_issue_async(page, board=False)
                    if reason == "timeout":
                        reason = "selector_timeout"
                    await batch.skip(row, reason, detail=f"final={sanitize_log_url(page.url)}, title={title!r}")
                    return

            async def safe_text(selector: str) -> str:
                loc = page.locator(selector).first
                if await loc.count() == 0:
                    return ""
                return clean_text(await loc.inner_text())

            experience_text = await safe_text("span.ki-user-tie >> xpath=../span[2]")
            extracted_location = await safe_text("span.ki-location >> xpath=../span[2]")
            job_type = await safe_text("span.ki-briefcase >> xpath=../span[2]")
            department = await safe_text("span.ki-building >> xpath=../span[2]")

            description = ""
            for sel in DESC_SELECTORS:
                container = page.locator(sel).first
                if await container.count() > 0:
                    # Preserve the entire container (prose + bullets) rather than dropping non-<li> text.
                    text = clean_text(await container.inner_text())
                    if text:
                        description = text
                        break

            if not description:
                reason, title = await inspect_page_issue_async(page, board=False)
                if reason == "timeout":
                    reason = "empty_or_short_description"
                await batch.skip(row, reason, detail=f"final={sanitize_log_url(page.url)}, title={title!r}")
                return

            extracted_date = None
            try:
                posting = extract_jsonld_jobposting(await page.content())
                if posting and posting.get("datePosted"):
                    extracted_date = parse_posted_date(posting["datePosted"])
                if not extracted_date:
                    meta_date = page.locator('meta[itemprop="datePosted"], meta[property="article:published_time"]').first
                    if await meta_date.count() > 0:
                        extracted_date = parse_posted_date(
                            await meta_date.get_attribute("content", timeout=2000)
                        )
            except Exception as exc:
                print(f"::warning::Job {job_id} date extraction skipped ({type(exc).__name__})")

            min_exp, max_exp = parse_experience_range(experience_text)
            payload = {
                "original_description": description,
                "min_exp": min_exp,
                "max_exp": max_exp,
                "job_type": normalize_job_type(job_type) or (job_type or None),
                "department": department or row.get("department"),
                "published_date": resolve_published_date(
                    extracted_date, row.get("published_date"), row.get("created_at")
                ),
                # Detail-page ki-location always wins over Stage 1's ambiguous span.font-large.
                "location": extracted_location or row.get("location"),
            }
            await batch.save(job_id, payload)
        finally:
            await page.close()


async def run_stage_2_enrichment(supabase):
    jobs = fetch_pending_jobs(supabase)
    if not jobs:
        print("No pending Keka jobs found.")
        return
    print(f"Enriching {len(jobs)} Keka jobs...")
    batch = EnrichmentBatch(supabase, len(jobs))

    sem = asyncio.Semaphore(MAX_CONCURRENT_PAGES)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", block_non_essential_resources_async)
        try:
            await batch.run_workers(jobs, lambda row: scrape_job_async(batch, context, row, sem))
        finally:
            await browser.close()
    batch.finish()


if __name__ == "__main__":
    client = create_supabase_from_env()
    failures = run_stage_1_discovery(client)
    asyncio.run(run_stage_2_enrichment(client))
    if failures:
        raise RuntimeError(f"{failures} Keka inserts failed")
