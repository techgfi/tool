import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys

from bs4 import BeautifulSoup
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
    extract_jsonld_jobposting,
    fetch_all_rows,
    fetch_sustain_companies,
    filter_boards_to_poll,
    html_to_text,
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

BATCH_SIZE = 20
MAX_LOAD_MORE = 50
CONCURRENCY = 5


def _extract_detail(html: str, job: dict) -> dict | None:
    soup = BeautifulSoup(html, "html.parser")
    location = job["location"]
    job_type = job["job_type"]
    department = job["department"]
    posted = job["posted"]

    loc_block = soup.select_one('div[data-ui="job-location"]')
    if loc_block:
        location = clean_text(loc_block.get_text(" ", strip=True)) or location
    type_tag = soup.find(attrs={"data-ui": "job-type"})
    if type_tag:
        job_type = normalize_job_type(type_tag.get_text(strip=True)) or job_type
    dept_tag = soup.find(attrs={"data-ui": "job-department"})
    if dept_tag:
        department = clean_text(dept_tag.get_text(strip=True)) or department

    parts = []
    for name in ("job-description", "job-requirements", "job-benefits"):
        sec = soup.find("section", {"data-ui": name})
        if sec:
            text = clean_text(sec.get_text(separator="\n", strip=True))
            if text:
                parts.append(text)
    description = "\n\n".join(parts)

    posting = extract_jsonld_jobposting(html)
    if posting:
        if not description and posting.get("description"):
            description = html_to_text(posting["description"])
        if not posted and posting.get("datePosted"):
            posted = parse_posted_date(posting["datePosted"])
        if not job_type and posting.get("employmentType"):
            emp = posting["employmentType"]
            emp = emp[0] if isinstance(emp, list) and emp else emp
            job_type = normalize_job_type(str(emp).replace("_", " "))

    if not description:
        return None
    if not location:
        meta_loc = soup.find("meta", property="og:locality")
        if meta_loc and meta_loc.get("content"):
            location = clean_text(meta_loc["content"])

    return {
        "company_sustain_id": job["company_sustain_id"],
        "title": job["title"],
        "job_url": job["url"],
        "location": location or None,
        "department": department or None,
        "published_date": posted or datetime.now(timezone.utc).date().isoformat(),
        "job_type": job_type or None,
        "original_description": description,
        "is_active": True,
    }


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
                    await page.goto(job["url"], timeout=45000, wait_until="domcontentloaded")
                    try:
                        await page.wait_for_selector('section[data-ui="job-description"]', timeout=12000)
                    except Exception:
                        pass
                    rec = _extract_detail(await page.content(), job)
                    if rec:
                        await batch.add(rec)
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
            if r.get("jobs_page_url") and "workable" in (r.get("ats_detected") or "").lower()
        ]
    )
    if not targets:
        print("No Workable companies found.")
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
                    response = page.goto(target["url"], timeout=45000, wait_until="domcontentloaded")
                    if response is None or response.status >= 400:
                        status = "failed"
                        obs_reason = f"http_{response.status}" if response is not None else "no_response"
                        continue
                    try:
                        page.wait_for_selector('li[data-ui="job"]', timeout=15000)
                    except Exception:
                        reason, _ = inspect_page_issue(page, board=True)
                        if reason in ACCESS_ISSUE_REASONS:
                            status = "failed"
                            obs_reason = reason
                        else:
                            obs_reason = reason
                        continue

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

                    jobs = page.locator('li[data-ui="job"]')
                    if jobs.count() > 0:
                        status = "success"
                    for i in range(jobs.count()):
                        job = jobs.nth(i)
                        title_el = job.locator('h3[data-ui="job-title"]').first
                        link_el = job.locator("a").first
                        if title_el.count() == 0 or link_el.count() == 0:
                            continue
                        title = clean_text(title_el.inner_text())
                        if not title or not is_sustainability_title(title):
                            continue
                        job_url = safe_url(page.url, link_el.get_attribute("href"))
                        if not job_url or job_url in seen_urls or job_url in existing_urls:
                            continue
                        seen_urls.add(job_url)

                        dept_el = job.locator('span[data-ui="job-department"]').first
                        type_el = job.locator('span[data-ui="job-type"]').first
                        posted_el = job.locator('small[data-ui="job-posted"]').first
                        loc_el = job.locator('[data-ui="job-location"]').first
                        jtype = clean_text(type_el.inner_text()) if type_el.count() > 0 else ""

                        discovered.append(
                            {
                                "company_name": target["company"],
                                "company_sustain_id": target["company_sustain_id"],
                                "title": title,
                                "url": job_url,
                                "department": clean_text(dept_el.inner_text()) if dept_el.count() > 0 else None,
                                "location": clean_text(loc_el.inner_text()) if loc_el.count() > 0 else None,
                                "job_type": normalize_job_type(jtype) or (jtype or None),
                                "posted": parse_posted_date(
                                    clean_text(posted_el.inner_text()) if posted_el.count() > 0 else "",
                                    prefer_day_first=False,
                                ),
                            }
                        )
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
    record_sustain_scrapes(supabase, observations, label="Workable")
    print(f"Workable done (saved={saved}, failed={failed}).")
    if failed:
        raise RuntimeError(f"{failed} Workable upserts failed")
    boards_failed = sum(1 for obs in observations if obs["status"] == "failed")
    if observations and boards_failed == len(observations):
        raise RuntimeError(f"All {boards_failed} Workable boards failed")
    if boards_failed:
        print(f"::warning::{boards_failed} of {len(observations)} Workable boards failed")


if __name__ == "__main__":
    run()
