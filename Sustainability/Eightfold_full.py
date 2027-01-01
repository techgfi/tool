import asyncio
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import re
import sys

from dotenv import load_dotenv
from playwright.async_api import async_playwright
from playwright.sync_api import sync_playwright

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scraper_utils import (
    ACCESS_ISSUE_REASONS,
    USER_AGENT,
    block_non_essential_resources,
    block_non_essential_resources_async,
    clean_text,
    create_supabase_from_env,
    fetch_all_rows,
    fetch_sustain_companies,
    filter_boards_to_poll,
    inspect_page_issue,
    is_sustainability_title,
    load_existing_urls,
    normalize_job_type,
    parse_posted_date,
    record_sustain_scrapes,
    safe_url,
    SustainabilityBatch,
)

load_dotenv()

SEARCH_KEYWORD = "india"
BATCH_SIZE = 20
MAX_PAGES = 40
CONCURRENCY = 5


async def _fetch_details(supabase, discovered: list[dict]) -> tuple[int, int, int]:
    sem = asyncio.Semaphore(CONCURRENCY)
    batch = SustainabilityBatch(supabase, BATCH_SIZE)
    detail_failed = 0

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", block_non_essential_resources_async)

        async def worker(job: dict):
            nonlocal detail_failed
            async with sem:
                page = await context.new_page()
                try:
                    await page.goto(job["url"], timeout=45000, wait_until="domcontentloaded")
                    await page.wait_for_selector("#job-description-container", timeout=15000)

                    posted_el = page.locator("//div[text()='Date posted']/following-sibling::div").first
                    posted = (
                        clean_text(await posted_el.inner_text(timeout=3000))
                        if await posted_el.count() > 0
                        else job["posted_initial"]
                    )
                    desc_el = page.locator("#job-description-container").first
                    description = clean_text(await desc_el.inner_text(timeout=3000)) if await desc_el.count() > 0 else ""
                    if not description:
                        return

                    match = re.search(r"Time Type:\s*([A-Za-z][A-Za-z -]*)", description)
                    raw_jt = match.group(1).strip() if match else ""
                    await batch.add(
                        {
                            "company_sustain_id": job["company_sustain_id"],
                            "title": job["title"],
                            "job_url": job["url"],
                            "location": job["location"] or None,
                            "published_date": (
                                parse_posted_date(posted, prefer_day_first=False)
                                or datetime.now(timezone.utc).date().isoformat()
                            ),
                            "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
                            "original_description": description,
                            "is_active": True,
                        }
                    )
                except Exception as exc:
                    detail_failed += 1
                    print(f"::warning::[Eightfold] Detail failed {job['url']}: {exc}")
                finally:
                    await page.close()

        try:
            await asyncio.gather(*(worker(j) for j in discovered))
        finally:
            await browser.close()
    saved, failed = await batch.finish()
    return saved, failed, detail_failed


def run():
    supabase = create_supabase_from_env()
    rows = fetch_sustain_companies(supabase, fetch_fn=fetch_all_rows)
    targets = filter_boards_to_poll(
        [
            {
                "id": r["id"],
                "company": (r.get("company_name") or "Unknown").strip(),
                "url": (r.get("jobs_page_url") or "").strip(),
                "company_sustain_id": r["id"],
                "poll_frequency": r.get("poll_frequency"),
            }
            for r in rows
            if r.get("jobs_page_url") and "eightfold" in (r.get("ats_detected") or "").lower()
        ]
    )
    if not targets:
        print("No Eightfold companies found.")
        return

    existing_urls = load_existing_urls(supabase, "jobs_sustain")
    seen_urls = set()
    discovered = []
    counts = Counter()
    observations = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for target in targets:
                started_at = datetime.now(timezone.utc).isoformat()
                context = browser.new_context(user_agent=USER_AGENT)
                context.route("**/*", block_non_essential_resources)
                page = context.new_page()
                try:
                    response = page.goto(target["url"], timeout=45000, wait_until="domcontentloaded")
                    if response is None or response.status >= 400:
                        status = response.status if response is not None else "no response"
                        counts["failed"] += 1
                        observations.append(
                            {
                                "url": target["url"],
                                "company": target["company"],
                                "company_sustain_id": target["company_sustain_id"],
                                "status": "failed",
                                "reason": f"http_{status}",
                                "started_at": started_at,
                                "finished_at": datetime.now(timezone.utc).isoformat(),
                            }
                        )
                        print(f"::warning::[Eightfold] Failed to load {target['company']}: HTTP {status}")
                        continue
                    try:
                        search = page.locator('[data-testid="position-location-search-search"]').first
                        search.wait_for(timeout=8000)
                        search.fill(SEARCH_KEYWORD)
                        search.press("Enter")
                        page.wait_for_timeout(2000)
                    except Exception:
                        print(f"::warning::[Eightfold] Location search input not found for {target['company']}")

                    seen_sigs = set()
                    total_seen = 0
                    blocked_reason = None
                    empty_reason = None
                    for _ in range(MAX_PAGES):
                        try:
                            page.wait_for_selector('[data-test-id="job-listing"]', timeout=10000)
                        except Exception:
                            if total_seen == 0:
                                reason, _ = inspect_page_issue(page, board=True)
                                if reason in ACCESS_ISSUE_REASONS:
                                    blocked_reason = reason
                                    print(f"::warning::[Eightfold] Board blocked ({reason}) for {target['company']}")
                                else:
                                    empty_reason = reason
                                    if reason != "empty":
                                        print(f"[Eightfold] {target['company']} returned no cards ({reason})")
                            break
                        cards = page.locator('[data-test-id="job-listing"]')
                        count = cards.count()
                        if count == 0:
                            break
                        first_sig = clean_text(cards.first.inner_text(timeout=3000))
                        if first_sig in seen_sigs:
                            break
                        seen_sigs.add(first_sig)
                        total_seen += count

                        for i in range(count):
                            try:
                                card = cards.nth(i)

                                def _first_match(selectors):
                                    for sel in selectors:
                                        loc = card.locator(sel).first
                                        if loc.count() > 0:
                                            return loc
                                    return None

                                title_loc = _first_match((".title-1aNJK", "[class*='title-']", "h2", "h3"))
                                if title_loc is None:
                                    continue
                                title = clean_text(title_loc.inner_text(timeout=3000))
                                if not title or not is_sustainability_title(title):
                                    continue
                                link_loc = card.locator("a").first
                                if link_loc.count() == 0:
                                    continue
                                job_url = safe_url(page.url, link_loc.get_attribute("href", timeout=3000))
                                if not job_url or job_url in seen_urls or job_url in existing_urls:
                                    continue
                                seen_urls.add(job_url)

                                loc_el = _first_match((".fieldValue-3kEar", "[class*='fieldValue-']"))
                                posted_el = _first_match((".subData-13Lm1", "[class*='subData-']"))
                                discovered.append(
                                    {
                                        "company_sustain_id": target["company_sustain_id"],
                                        "title": title,
                                        "url": job_url,
                                        "location": clean_text(loc_el.inner_text(timeout=3000)) if loc_el is not None else "",
                                        "posted_initial": clean_text(posted_el.inner_text(timeout=3000)) if posted_el is not None else "",
                                    }
                                )
                            except Exception:
                                continue

                        next_btn = page.locator('button[aria-label="Next jobs"]').first
                        if next_btn.count() == 0 or not next_btn.is_visible() or not next_btn.is_enabled():
                            break
                        if next_btn.get_attribute("aria-disabled") == "true":
                            break
                        try:
                            next_btn.click(timeout=5000)
                            page.wait_for_timeout(2000)
                        except Exception:
                            break
                    outcome = "failed" if blocked_reason else ("ok" if total_seen else "empty")
                    counts[outcome] += 1
                    observations.append(
                        {
                            "url": target["url"],
                            "company": target["company"],
                            "company_sustain_id": target["company_sustain_id"],
                            "status": "success" if outcome == "ok" else outcome,
                            "reason": blocked_reason or empty_reason,
                            "started_at": started_at,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                except Exception as exc:
                    counts["failed"] += 1
                    observations.append(
                        {
                            "url": target["url"],
                            "company": target["company"],
                            "company_sustain_id": target["company_sustain_id"],
                            "status": "failed",
                            "reason": type(exc).__name__,
                            "started_at": started_at,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                    print(f"::warning::[Eightfold] Error on {target['company']}: {exc}")
                finally:
                    context.close()
        finally:
            browser.close()

    print(f"Phase 1: discovered {len(discovered)} sustainability jobs.")
    saved, failed, detail_failed = asyncio.run(_fetch_details(supabase, discovered)) if discovered else (0, 0, 0)
    record_sustain_scrapes(supabase, observations, label="Eightfold")
    print(
        f"Eightfold done (boards_ok={counts['ok']}, boards_empty={counts['empty']}, "
        f"boards_failed={counts['failed']}, detail_failed={detail_failed}, "
        f"saved={saved}, failed={failed})."
    )
    if failed:
        raise RuntimeError(f"{failed} Eightfold upserts failed")
    if discovered and not saved and detail_failed == len(discovered):
        raise RuntimeError(f"All {detail_failed} Eightfold detail fetches failed")
    if counts["failed"] == len(targets):
        raise RuntimeError(f"All {counts['failed']} Eightfold boards failed")
    if counts["failed"]:
        print(f"::warning::{counts['failed']} of {len(targets)} Eightfold boards failed")


if __name__ == "__main__":
    run()
