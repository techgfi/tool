import asyncio
from pathlib import Path
import sys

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
    fetch_all_rows,
    is_sustainability_title,
    load_existing_urls,
    normalize_job_type,
    parse_posted_date,
    safe_url,
    upsert_jobs_batched,
)

load_dotenv()

SEARCH_KEYWORD = "india"
CONCURRENCY = 5
BATCH_SIZE = 20
MAX_PAGES = 40


def safe_inner_text(locator, timeout=3000, default=""):
    try:
        if locator.count() == 0:
            return default
        return clean_text(locator.first.inner_text(timeout=timeout)) or default
    except Exception:
        return default


def safe_get_attribute(locator, attr, timeout=3000, default=None):
    try:
        if locator.count() == 0:
            return default
        return locator.first.get_attribute(attr, timeout=timeout) or default
    except Exception:
        return default


def discover_jobs_for_company(page, target: dict, seen: set[str], existing_urls: set[str], jobs: list[dict]):
    base = target["url"]
    print(f"Scanning: {target['company']}")
    try:
        page.goto(base, timeout=45000, wait_until="domcontentloaded")
    except Exception as exc:
        print(f"  -> Failed to load {target['company']}: {exc}")
        return

    try:
        search = page.get_by_placeholder("Search").first
        search.wait_for(timeout=8000)
        search.fill(SEARCH_KEYWORD, timeout=5000)
        search.press("Enter")
        page.wait_for_timeout(2000)
    except Exception:
        pass

    try:
        page.wait_for_selector('[data-automation-id="jobTitle"]', timeout=10000)
    except Exception:
        return

    seen_sigs = set()
    for _ in range(MAX_PAGES):
        cards = page.locator('//li[.//*[@data-automation-id="jobTitle"]]')
        count = cards.count()
        if count == 0:
            break
        first_title_el = cards.first.locator('[data-automation-id="jobTitle"]')
        first_sig = f"{safe_inner_text(first_title_el)}|{safe_get_attribute(first_title_el, 'href')}"
        if first_sig in seen_sigs:
            break
        seen_sigs.add(first_sig)

        for i in range(count):
            try:
                card = cards.nth(i)
                t = card.locator('[data-automation-id="jobTitle"]')
                title = safe_inner_text(t)
                if not title or not is_sustainability_title(title):
                    continue
                job_url = safe_url(page.url, safe_get_attribute(t, "href"))
                if not job_url or job_url in seen or job_url in existing_urls:
                    continue
                seen.add(job_url)
                jobs.append(
                    {
                        "company_sustain_id": target["company_sustain_id"],
                        "title": title,
                        "url": job_url,
                    }
                )
            except Exception:
                continue

        nxt = page.locator('button[aria-label="next" i], button[data-uxi-element-id="next"]').first
        if nxt.count() == 0 or not nxt.is_visible() or not nxt.is_enabled():
            break
        if nxt.get_attribute("aria-disabled") == "true":
            break
        try:
            nxt.click(timeout=5000)
            page.wait_for_timeout(2000)
        except Exception:
            break


async def _fetch_details(supabase, discovered: list[dict]) -> tuple[int, int]:
    sem = asyncio.Semaphore(CONCURRENCY)
    batch = []
    saved_total = 0
    failed_total = 0

    async def flush():
        nonlocal saved_total, failed_total
        if not batch:
            return
        chunk = list(batch)
        batch.clear()
        s, fl = await asyncio.to_thread(upsert_jobs_batched, supabase, "jobs_sustain", chunk, BATCH_SIZE)
        saved_total += s
        failed_total += fl

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", block_non_essential_resources_async)

        async def worker(job: dict):
            async with sem:
                page = await context.new_page()
                try:
                    await page.goto(job["url"], timeout=45000, wait_until="domcontentloaded")
                    await page.wait_for_selector('[data-automation-id="jobPostingDescription"]', timeout=20000)

                    async def safe_async(sel: str) -> str:
                        loc = page.locator(sel).first
                        if await loc.count() == 0:
                            return ""
                        return clean_text(await loc.inner_text(timeout=3000))

                    description = await safe_async('[data-automation-id="jobPostingDescription"]')
                    if not description:
                        return
                    raw_jt = await safe_async('[data-automation-id="time"] dd')
                    batch.append(
                        {
                            "company_sustain_id": job["company_sustain_id"],
                            "title": job["title"],
                            "job_url": job["url"],
                            "location": await safe_async('[data-automation-id="locations"] dd') or None,
                            "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
                            "published_date": parse_posted_date(
                                await safe_async('[data-automation-id="postedOn"] dd'),
                                prefer_day_first=False,
                            ),
                            "original_description": description,
                            "is_active": True,
                        }
                    )
                    if len(batch) >= BATCH_SIZE:
                        await flush()
                except Exception as exc:
                    print(f"Detail failed {job['url']}: {exc}")
                finally:
                    await page.close()

        try:
            await asyncio.gather(*(worker(j) for j in discovered))
            await flush()
        finally:
            await browser.close()
    return saved_total, failed_total


def run():
    supabase = create_supabase_from_env()
    rows = fetch_all_rows(
        lambda: supabase.table("companies_sustain")
        .select("id, company_name, jobs_page_url, ats_detected")
        .order("id")
    )
    targets = [
        {
            "company": (r.get("company_name") or "Unknown").strip(),
            "url": (r.get("jobs_page_url") or "").strip(),
            "company_sustain_id": r["id"],
        }
        for r in rows
        if r.get("jobs_page_url") and "workday" in (r.get("ats_detected") or "").lower()
    ]
    if not targets:
        print("No Workday companies found.")
        return

    existing_urls = load_existing_urls(supabase, "jobs_sustain")
    seen = set()
    discovered = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT)
        context.route("**/*", block_non_essential_resources)
        page = context.new_page()
        try:
            for target in targets:
                try:
                    discover_jobs_for_company(page, target, seen, existing_urls, discovered)
                except Exception as exc:
                    print(f"  -> Aborting {target['company']}: {exc}")
        finally:
            browser.close()

    print(f"Phase 1: discovered {len(discovered)} sustainability jobs.")
    saved, failed = asyncio.run(_fetch_details(supabase, discovered)) if discovered else (0, 0)
    print(f"Workday done (saved={saved}, failed={failed}).")
    if failed:
        raise RuntimeError(f"{failed} Workday upserts failed")


if __name__ == "__main__":
    run()
