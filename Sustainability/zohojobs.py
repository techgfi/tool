import asyncio
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import sys
import threading
import time

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.async_api import async_playwright
import requests

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scraper_utils import (
    ACCESS_ISSUE_REASONS,
    USER_AGENT,
    block_non_essential_resources_async,
    clean_text,
    create_supabase_from_env,
    dedupe_by_url,
    fetch_all_rows,
    inspect_page_issue_async,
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
FALLBACK_SELECTORS = (
    "a.cw-1-title",
    "a.cw-3-title",
    "a.zp_career_site_job_title",
    "a.jobdetail",
    "a[href*='/jobs/']",
    "a[href*='JobOpenings']",
    "a[href*='jobdetail']",
)
SKIP_TITLES = ("visit website", "zoho recruit", "sign in", "login", "register")
_thread_local = threading.local()


def _prefer_day_first(url: str) -> bool:
    low = (url or "").lower()
    return ".zohorecruit.in" in low or ".zohorecruit.eu" in low or ".in/" in low or ".eu/" in low


def _http_get_html(url: str, timeout: int = 20, retries: int = 2) -> str | None:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})
        _thread_local.session = session
    last_reason = None
    for attempt in range(retries):
        try:
            resp = session.get(url, timeout=timeout)
            if resp.status_code == 200:
                return resp.text
            last_reason = f"HTTP {resp.status_code}"
            if resp.status_code not in (429, 500, 502, 503, 504):
                break
        except Exception as exc:
            last_reason = type(exc).__name__
        if attempt < retries - 1:
            time.sleep(1.5 * (attempt + 1))
    if last_reason:
        print(f"::warning::[Zoho] HTTP failed for {url.split('?', 1)[0]} ({last_reason})")
    return None


def _parse_listing_soup(soup: BeautifulSoup, url: str, company_sustain_id) -> list[dict]:
    jobs = []
    for row in soup.select("tr.jobDetailRow"):
        cols = row.find_all("td")
        if len(cols) < 4:
            continue
        title = cols[1].get_text(strip=True)
        if not title or not is_sustainability_title(title):
            continue
        link = cols[0].find("a", class_="jobdetail") or row.find("a", href=True)
        job_url = safe_url(url, link.get("href") if link else None)
        if not job_url:
            continue
        jobs.append(
            {
                "company_sustain_id": company_sustain_id,
                "title": title,
                "job_url": job_url,
                "job_type": cols[0].get_text(strip=True) or None,
                "posted": parse_posted_date(cols[2].get_text(strip=True), prefer_day_first=_prefer_day_first(url)),
                "location": cols[3].get_text(strip=True) or None,
            }
        )
    if jobs:
        return dedupe_by_url(jobs)

    for card in soup.select("div.cw-filter-joblist"):
        a = card.select_one("a.cw-3-title")
        if not a:
            continue
        title = a.get_text(strip=True)
        if not title or not is_sustainability_title(title):
            continue
        job_url = safe_url(url, a.get("href"))
        if not job_url:
            continue
        loc_el = card.select_one("p.filter-subhead")
        location = ""
        if loc_el:
            exp = loc_el.select_one("span.search-work-experience")
            if exp:
                exp.extract()
            location = loc_el.get_text(" ", strip=True)
        type_el = card.select_one("span.cw-full-time")
        posted_el = card.select_one("span.search-date-opened")
        jobs.append(
            {
                "company_sustain_id": company_sustain_id,
                "title": title,
                "job_url": job_url,
                "job_type": type_el.get_text(strip=True) if type_el else None,
                "posted": parse_posted_date(
                    posted_el.get_text(strip=True) if posted_el else "",
                    prefer_day_first=_prefer_day_first(url),
                ),
                "location": location or None,
            }
        )
    if jobs:
        return dedupe_by_url(jobs)

    for sel in FALLBACK_SELECTORS:
        found = []
        for a in soup.select(sel):
            job_url = safe_url(url, a.get("href"))
            title = clean_text(a.get_text(" ", strip=True))
            if not job_url or not title or any(tok in title.lower() for tok in SKIP_TITLES):
                continue
            trimmed = job_url.rstrip("/").lower()
            if trimmed == url.rstrip("/").lower() or trimmed.endswith("/jobs/careers"):
                continue
            if is_sustainability_title(title):
                found.append(
                    {
                        "company_sustain_id": company_sustain_id,
                        "title": title,
                        "job_url": job_url,
                        "job_type": None,
                        "posted": None,
                        "location": None,
                    }
                )
        if found:
            return dedupe_by_url(found)
    return []


def _parse_detail_soup(soup: BeautifulSoup) -> dict:
    data = {
        "title": "",
        "posted": "",
        "experience": "",
        "job_type": "",
        "location_parts": [],
        "description": "",
        "department": "",
        "industry": "",
    }
    for sel in ("div.tem3-titleBlock h1", "div.tem4-col2_hdr h2", "div.cw-jobheader-information h1"):
        el = soup.select_one(sel)
        if el:
            data["title"] = clean_text(el.get_text(" ", strip=True).split("\n")[0])
            break
    for sel in ("div.job-dec-block_new", "div.cw-jobdescription", "div.temp4-content", "span#spandesc", "div.tem3ContentBlock"):
        el = soup.select_one(sel)
        if el:
            data["description"] = clean_text(el.get_text("\n", strip=True))
            break

    def apply_kv(label: str, value: str):
        lbl = (label or "").lower().strip()
        val = clean_text(value)
        if not lbl or not val:
            return
        if any(x in lbl for x in ("closing", "expiry", "expire", "target date", "deadline", "valid through", "last date", "end date", "application end")):
            return
        if any(x in lbl for x in ("date opened", "posted on", "date posted", "published")) and not data["posted"]:
            data["posted"] = val
        elif "job type" in lbl and not data["job_type"]:
            data["job_type"] = val
        elif "experience" in lbl and not data["experience"]:
            data["experience"] = val
        elif ("department" in lbl or "function" in lbl) and not data["department"]:
            data["department"] = val
        elif "industry" in lbl and not data["industry"]:
            data["industry"] = val
        elif any(x in lbl for x in ("location", "city", "state", "province", "country", "region")):
            if val.lower() not in {p.lower() for p in data["location_parts"]}:
                data["location_parts"].append(val)

    for li in soup.select("ul.cw-summary-list li"):
        spans = li.find_all("span")
        if len(spans) >= 2:
            apply_kv(spans[0].get_text(strip=True), spans[1].get_text(strip=True))
    for block in soup.select("div.tem3ContentBlock div.tem3-TextCont"):
        lbl = block.find("span")
        val = block.select_one("div.tem3-RightSideText")
        if lbl and val:
            apply_kv(lbl.get_text(" ", strip=True), val.get_text(" ", strip=True))

    data["raw_location"] = ", ".join(data["location_parts"])
    return data


async def _fetch_html_pw(context, url: str, wait_ms: int = 2000) -> str | None:
    page = await context.new_page()
    try:
        response = await page.goto(url, timeout=45000, wait_until="domcontentloaded")
        if response is None or response.status >= 400:
            status = response.status if response is not None else "no response"
            print(f"::warning::[Zoho] PW failed for {url.split('?', 1)[0]} (HTTP {status})")
            return None
        await page.wait_for_timeout(wait_ms)
        reason, _ = await inspect_page_issue_async(page, board=True)
        if reason in ACCESS_ISSUE_REASONS:
            print(f"::warning::[Zoho] Board blocked ({reason}) for {url.split('?', 1)[0]}")
            return None
        return await page.content()
    except Exception as exc:
        print(f"::warning::[Zoho] PW error for {url.split('?', 1)[0]} ({type(exc).__name__})")
        return None
    finally:
        await page.close()


async def _run_async(supabase, targets: list[dict], existing_urls: set[str]) -> tuple[int, int, Counter]:
    sem = asyncio.Semaphore(CONCURRENCY)
    discovered = []
    seen_urls = set()
    counts = Counter()
    observations = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", block_non_essential_resources_async)

        async def discover(target: dict):
            async with sem:
                started_at = datetime.now(timezone.utc).isoformat()
                jobs = []
                got_page = False
                html = await asyncio.to_thread(_http_get_html, target["url"], 15)
                if html:
                    got_page = True
                    jobs = _parse_listing_soup(BeautifulSoup(html, "html.parser"), target["url"], target["company_sustain_id"])
                if not jobs:
                    pw_html = await _fetch_html_pw(context, target["url"], wait_ms=2500)
                    if pw_html:
                        got_page = True
                        jobs = _parse_listing_soup(BeautifulSoup(pw_html, "html.parser"), target["url"], target["company_sustain_id"])
                    else:
                        got_page = False
                finished_at = datetime.now(timezone.utc).isoformat()
                if not got_page:
                    counts["boards_failed"] += 1
                    observations.append(
                        {"url": target["url"], "status": "failed", "started_at": started_at, "finished_at": finished_at}
                    )
                    print(f"::warning::[Zoho] Failed to load {target['company']} ({target['url'].split('?', 1)[0]})")
                    return
                counts["boards_ok" if jobs else "boards_empty"] += 1
                observations.append(
                    {
                        "url": target["url"],
                        "status": "success" if jobs else "empty",
                        "started_at": started_at,
                        "finished_at": finished_at,
                    }
                )
                for job in jobs:
                    url = job["job_url"]
                    if url not in seen_urls and url not in existing_urls:
                        seen_urls.add(url)
                        discovered.append(job)

        try:
            await asyncio.gather(*(discover(t) for t in targets))
            counts["discovered"] = len(discovered)
            print(f"Phase 1: discovered {len(discovered)} sustainability jobs.")

            batch = SustainabilityBatch(supabase, BATCH_SIZE)

            async def enrich(job: dict):
                async with sem:
                    url = job["job_url"]
                    details = None
                    html = await asyncio.to_thread(_http_get_html, url, 20)
                    if html:
                        details = _parse_detail_soup(BeautifulSoup(html, "html.parser"))
                    if not details or not details["description"]:
                        pw_html = await _fetch_html_pw(context, url, wait_ms=1500)
                        if pw_html:
                            details = _parse_detail_soup(BeautifulSoup(pw_html, "html.parser"))
                    if not details or not details["description"]:
                        counts["detail_failed"] += 1
                        print(f"::warning::[Zoho] Missing description for {url.split('?', 1)[0]}")
                        return
                    min_exp, max_exp = parse_experience_range(details["experience"])
                    posted = parse_posted_date(details["posted"], prefer_day_first=_prefer_day_first(url))
                    raw_jt = details["job_type"] or job["job_type"]
                    await batch.add(
                        {
                            "company_sustain_id": job["company_sustain_id"],
                            "title": details["title"] or job["title"],
                            "job_url": url,
                            "location": details["raw_location"] or job["location"] or None,
                            "department": details["department"] or None,
                            "published_date": posted or job["posted"] or datetime.now(timezone.utc).date().isoformat(),
                            "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
                            "min_exp": min_exp,
                            "max_exp": max_exp,
                            "original_description": details["description"],
                            "is_active": True,
                        }
                    )

            await asyncio.gather(*(enrich(j) for j in discovered))
            saved, failed = await batch.finish()
            return saved, failed, counts, observations
        finally:
            await browser.close()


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
        if r.get("jobs_page_url") and "zoho" in (r.get("ats_detected") or "").lower()
    ]
    if not targets:
        print("No Zoho companies found.")
        return

    existing_urls = load_existing_urls(supabase, "jobs_sustain")
    saved, failed, counts, observations = asyncio.run(_run_async(supabase, targets, existing_urls))
    record_sustain_scrapes(supabase, observations, label="Zoho")
    print(
        f"Zoho done (boards_ok={counts['boards_ok']}, boards_empty={counts['boards_empty']}, "
        f"boards_failed={counts['boards_failed']}, detail_failed={counts['detail_failed']}, "
        f"saved={saved}, failed={failed})."
    )
    if failed:
        raise RuntimeError(f"{failed} Zoho upserts failed")
    if counts["discovered"] and not saved and counts["detail_failed"] == counts["discovered"]:
        raise RuntimeError(f"All {counts['detail_failed']} Zoho detail fetches failed")
    if counts["boards_failed"] == len(targets):
        raise RuntimeError(f"All {counts['boards_failed']} Zoho boards failed")
    if counts["boards_failed"]:
        print(f"::warning::{counts['boards_failed']} of {len(targets)} Zoho boards failed")


if __name__ == "__main__":
    run()
