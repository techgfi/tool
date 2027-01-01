import asyncio
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
from urllib.parse import urlparse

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
    parse_experience_range,
    parse_posted_date,
    record_sustain_scrapes,
    safe_url,
    SustainabilityBatch,
)

load_dotenv()

BATCH_SIZE = 20
CONCURRENCY = 5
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


async def _fetch_details(supabase, discovered: list[dict]) -> tuple[int, int]:
    sem = asyncio.Semaphore(CONCURRENCY)
    batch = SustainabilityBatch(supabase, BATCH_SIZE)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", block_non_essential_resources_async)

        async def worker(job: dict):
            async with sem:
                page = await context.new_page()
                try:
                    await page.goto(job["url"], timeout=30000, wait_until="domcontentloaded")
                    try:
                        await page.wait_for_selector(
                            ".job-description-container, .job-description, quill-view-html", timeout=15000
                        )
                    except Exception:
                        try:
                            await page.wait_for_selector("span.ki-user-tie, span.ki-location", timeout=5000)
                            await page.wait_for_timeout(800)
                        except Exception:
                            return

                    async def safe_text(sel: str) -> str:
                        loc = page.locator(sel).first
                        return clean_text(await loc.inner_text()) if await loc.count() > 0 else ""

                    experience_text = await safe_text("span.ki-user-tie >> xpath=../span[2]")
                    extracted_location = await safe_text("span.ki-location >> xpath=../span[2]")
                    enrich_job_type = await safe_text("span.ki-briefcase >> xpath=../span[2]")
                    department = await safe_text("span.ki-building >> xpath=../span[2]")

                    description = ""
                    for sel in DESC_SELECTORS:
                        loc = page.locator(sel).first
                        if await loc.count() > 0:
                            # Preserve full prose + bullets instead of keeping only <li> items.
                            text = clean_text(await loc.inner_text())
                            if text:
                                description = text
                                break
                    if not description:
                        return

                    min_exp, max_exp = parse_experience_range(experience_text)
                    raw_jt = enrich_job_type or job["job_type"]
                    await batch.add(
                        {
                            "company_sustain_id": job["company_sustain_id"],
                            "title": job["title"],
                            "job_url": job["url"],
                            "location": extracted_location or job["location"] or None,
                            "department": department or None,
                            "published_date": job["posted"] or datetime.now(timezone.utc).date().isoformat(),
                            "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
                            "min_exp": min_exp,
                            "max_exp": max_exp,
                            "original_description": description,
                            "is_active": True,
                        }
                    )
                except Exception as exc:
                    print(f"  -> Detail failed {job['url']}: {exc}")
                finally:
                    await page.close()

        try:
            await asyncio.gather(*(worker(j) for j in discovered))
        finally:
            await browser.close()
    return await batch.finish()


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
            if r.get("jobs_page_url") and "keka" in (r.get("ats_detected") or "").lower()
        ]
    )
    if not targets:
        print("No Keka companies found.")
        return

    existing_urls = load_existing_urls(supabase, "jobs_sustain")
    seen_urls = set()
    discovered = []
    observations = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT)
        context.route("**/*", block_non_essential_resources)
        page = context.new_page()
        try:
            for target in targets:
                started_at = datetime.now(timezone.utc).isoformat()
                status = "empty"
                obs_reason = None
                try:
                    response = page.goto(target["url"], timeout=30000, wait_until="domcontentloaded")
                    if response is None or response.status >= 400:
                        status = "failed"
                        obs_reason = f"http_{response.status}" if response is not None else "no_response"
                        continue
                    try:
                        page.wait_for_selector(JOB_CARD_SELECTOR, timeout=15000)
                    except Exception:
                        reason, _ = inspect_page_issue(page, board=True)
                        if reason in ACCESS_ISSUE_REASONS:
                            status = "failed"
                            obs_reason = reason
                        else:
                            obs_reason = reason
                        continue
                    cards = page.query_selector_all(JOB_CARD_SELECTOR)
                    if cards:
                        status = "success"
                    for card in cards:
                        try:
                            raw_url = card.get_attribute("href")
                            job_url = safe_url(page.url, raw_url)
                            if raw_url and not str(raw_url).startswith("http") and job_url:
                                m = re.search(r"jobdetails/([A-Za-z0-9-]+)", str(raw_url))
                                if m:
                                    parsed = urlparse(page.url)
                                    job_url = f"{parsed.scheme}://{parsed.netloc}/careers/jobdetails/{m.group(1)}"
                            if not job_url or job_url in seen_urls or job_url in existing_urls:
                                continue

                            title_el = card.query_selector("h4.kh-job-title, h3.job-title")
                            title = clean_text(title_el.inner_text()) if title_el else ""
                            if not title or not is_sustainability_title(title):
                                continue
                            seen_urls.add(job_url)

                            posted_el = card.query_selector("small, span.text-secondary")
                            type_el = card.query_selector(".job-type, .type")
                            location = ""
                            for loc_el in card.query_selector_all("span.font-large"):
                                raw_loc = clean_text(loc_el.inner_text())
                                if raw_loc and not _looks_like_experience(raw_loc):
                                    location = raw_loc
                                    break

                            discovered.append(
                                {
                                    "company_sustain_id": target["company_sustain_id"],
                                    "title": title,
                                    "url": job_url,
                                    "location": location,
                                    "job_type": clean_text(type_el.inner_text()) if type_el else "",
                                    "posted": parse_posted_date(clean_text(posted_el.inner_text()) if posted_el else ""),
                                }
                            )
                        except Exception:
                            continue
                except Exception as exc:
                    status = "failed"
                    obs_reason = type(exc).__name__
                    print(f"  -> Error on {target['company']}: {exc}")
                finally:
                    observations.append(
                        {
                            "url": target["url"],
                            "company": target["company"],
                            "company_sustain_id": target["company_sustain_id"],
                            "status": status,
                            "reason": obs_reason,
                            "started_at": started_at,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
        finally:
            browser.close()

    print(f"Phase 1: discovered {len(discovered)} sustainability jobs.")
    saved, failed = asyncio.run(_fetch_details(supabase, discovered)) if discovered else (0, 0)
    record_sustain_scrapes(supabase, observations, label="Keka")
    print(f"Keka done (saved={saved}, failed={failed}).")
    if failed:
        raise RuntimeError(f"{failed} Keka upserts failed")
    boards_failed = sum(1 for obs in observations if obs["status"] == "failed")
    if observations and boards_failed == len(observations):
        raise RuntimeError(f"All {boards_failed} Keka boards failed")
    if boards_failed:
        print(f"::warning::{boards_failed} of {len(observations)} Keka boards failed")


if __name__ == "__main__":
    run()
