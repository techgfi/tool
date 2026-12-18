import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import threading
import time
import uuid

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.async_api import async_playwright
import requests

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scraper_utils import (
    USER_AGENT,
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
CONCURRENCY = 5
MAX_PENDING_JOBS = 300
PENDING_DAYS = 90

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


def _prefer_day_first(url: str) -> bool:
    low = (url or "").lower()
    return ".zohorecruit.in" in low or ".zohorecruit.eu" in low or ".in/" in low or ".eu/" in low


def _normalize_job(scrape_uuid, title="", job_type="", posted="", job_url="", location="", source_url=""):
    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "created_at": now_iso,
        "updated_at": now_iso,
        "scrape_id": scrape_uuid,
        "title": clean_text(title),
        "job_url": job_url,
        "is_active": True,
        "published_date": parse_posted_date(posted, prefer_day_first=_prefer_day_first(source_url)),
        "job_type": normalize_job_type(job_type) or (clean_text(job_type) or None),
        "location": clean_text(location) or None,
        "original_description": None,
        "internal_slug": None,
        "min_exp": None,
        "max_exp": None,
        "department": None,
        "industry": None,
    }


def _parse_listing_soup(soup: BeautifulSoup, url: str, scrape_uuid: str) -> list[dict]:
    jobs = []
    for row in soup.select("tr.jobDetailRow"):
        cols = row.find_all("td")
        if len(cols) < 4:
            continue
        link = cols[0].find("a", class_="jobdetail") or row.find("a", href=True)
        job_url = safe_url(url, link.get("href") if link else None)
        title = cols[1].get_text(strip=True)
        if not job_url or not title:
            continue
        jobs.append(
            _normalize_job(
                scrape_uuid=scrape_uuid,
                title=title,
                job_type=cols[0].get_text(strip=True),
                posted=cols[2].get_text(strip=True),
                location=cols[3].get_text(strip=True),
                job_url=job_url,
                source_url=url,
            )
        )
    if jobs:
        return dedupe_by_url(jobs)

    for card in soup.select("div.cw-filter-joblist"):
        a = card.select_one("a.cw-3-title")
        if not a:
            continue
        job_url = safe_url(url, a.get("href"))
        title = a.get_text(strip=True)
        if not job_url or not title:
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
            _normalize_job(
                scrape_uuid=scrape_uuid,
                title=title,
                job_type=type_el.get_text(strip=True) if type_el else "",
                posted=posted_el.get_text(strip=True) if posted_el else "",
                location=location,
                job_url=job_url,
                source_url=url,
            )
        )
    if jobs:
        return dedupe_by_url(jobs)

    for sel in FALLBACK_SELECTORS:
        found = []
        for a in soup.select(sel):
            job_url = safe_url(url, a.get("href"))
            title = clean_text(a.get_text(" ", strip=True))
            if not job_url or not title:
                continue
            if any(tok in title.lower() for tok in SKIP_TITLES):
                continue
            trimmed = job_url.rstrip("/").lower()
            if trimmed == url.rstrip("/").lower() or trimmed.endswith("/jobs/careers"):
                continue
            found.append(_normalize_job(scrape_uuid=scrape_uuid, title=title, job_url=job_url, source_url=url))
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
        if not label or not value:
            return
        lbl = label.lower().strip()
        val = clean_text(value)
        if not val:
            return
        if any(x in lbl for x in ("closing", "expiry", "expire", "target date", "deadline")):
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


_thread_local = threading.local()


def _http_get_html(url: str, timeout: int = 20) -> str | None:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})
        _thread_local.session = session
    try:
        resp = session.get(url, timeout=timeout)
        return resp.text if resp.status_code == 200 else None
    except Exception:
        return None


def save_scrapes_and_jobs(supabase, scrapes: list[dict], jobs: list[dict]) -> int:
    if scrapes:
        retry_call(lambda: supabase.table(SCRAPES_TABLE).upsert(scrapes).execute())
    deduped = dedupe_by_url(jobs)
    if not deduped:
        return 0
    existing = set()
    urls = [j["job_url"] for j in deduped]
    for i in range(0, len(urls), 50):
        batch = urls[i : i + 50]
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


async def _fetch_html_pw(context, url: str, wait_ms: int = 2000) -> str | None:
    page = await context.new_page()
    try:
        await page.goto(url, timeout=45000, wait_until="domcontentloaded")
        await page.wait_for_timeout(wait_ms)
        return await page.content()
    except Exception as exc:
        print(f"Playwright error on {url}: {exc}")
        return None
    finally:
        await page.close()


async def run_discovery(supabase) -> int:
    start = time.time()
    companies = fetch_all_rows(
        lambda: supabase.table("ats_website").select("id, ats_name, ats_url").order("id")
    )
    zoho_companies = [c for c in companies if str(c.get("ats_name") or "").strip().lower() == "zoho recruit"]
    print(f"Found {len(zoho_companies)} Zoho Recruit companies.")

    sem = asyncio.Semaphore(CONCURRENCY)
    all_scrapes, all_jobs = [], []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", block_non_essential_resources_async)

        async def worker(row):
            url = row.get("ats_url")
            if not url:
                return
            async with sem:
                scrape_uuid = str(uuid.uuid4())
                now_iso = datetime.now(timezone.utc).isoformat()
                jobs = []
                html = await asyncio.to_thread(_http_get_html, url, 15)
                if html:
                    jobs = _parse_listing_soup(BeautifulSoup(html, "html.parser"), url, scrape_uuid)
                status = "empty" if html is not None else "failed"
                if not jobs:
                    pw_html = await _fetch_html_pw(context, url, wait_ms=2500)
                    if pw_html is not None:
                        jobs = _parse_listing_soup(BeautifulSoup(pw_html, "html.parser"), url, scrape_uuid)
                        status = "success" if jobs else "empty"
                elif jobs:
                    status = "success"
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

        try:
            await asyncio.gather(*(worker(r) for r in zoho_companies))
        finally:
            await browser.close()

    failed = save_scrapes_and_jobs(supabase, all_scrapes, all_jobs)
    print(f"Stage 1 done in {time.time() - start:.1f}s (discovered={len(all_jobs)}, insert_failed={failed})")
    return failed


async def run_enrichment(supabase):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PENDING_DAYS)).isoformat()
    res = retry_call(
        lambda: supabase.table(JOBS_TABLE)
        .select("id, job_url, scrapes!inner(ats_website!inner(ats_name))")
        .eq("is_active", True)
        .is_("original_description", "null")
        .gte("created_at", cutoff)
        .ilike("scrapes.ats_website.ats_name", "zoho recruit")
        .order("id", desc=True)
        .limit(MAX_PENDING_JOBS)
        .execute()
    )
    jobs = res.data or []
    if not jobs:
        print("No pending Zoho Recruit jobs.")
        return
    print(f"Enriching {len(jobs)} Zoho Recruit jobs...")

    sem = asyncio.Semaphore(CONCURRENCY)
    updated = 0

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", block_non_essential_resources_async)

        async def worker(job):
            nonlocal updated
            url = job.get("job_url")
            job_id = job.get("id")
            if not url or not str(url).startswith("http"):
                return
            async with sem:
                details = None
                html = await asyncio.to_thread(_http_get_html, url, 20)
                if html:
                    details = _parse_detail_soup(BeautifulSoup(html, "html.parser"))
                # Fall back to Playwright whenever the description is missing, not just when title is absent.
                if not details or not details["description"]:
                    pw_html = await _fetch_html_pw(context, url, wait_ms=1500)
                    if pw_html:
                        details = _parse_detail_soup(BeautifulSoup(pw_html, "html.parser"))
                if not details or not details["description"]:
                    return

                min_exp, max_exp = parse_experience_range(details["experience"])
                posted = parse_posted_date(details["posted"], prefer_day_first=_prefer_day_first(url))
                payload = {
                    "title": details["title"] or None,
                    "original_description": details["description"],
                    "job_type": normalize_job_type(details["job_type"]) or (details["job_type"] or None),
                    "published_date": posted,
                    "min_exp": min_exp,
                    "max_exp": max_exp,
                    "location": details["raw_location"] or None,
                    "department": details["department"] or None,
                    "industry": details["industry"] or None,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                payload = {k: v for k, v in payload.items() if v is not None}
                try:
                    await asyncio.to_thread(
                        lambda: retry_call(
                            lambda: supabase.table(JOBS_TABLE).update(payload).eq("id", job_id).execute()
                        )
                    )
                    updated += 1
                except Exception as exc:
                    print(f"Update failed ID {job_id}: {exc}")

        try:
            await asyncio.gather(*(worker(j) for j in jobs))
        finally:
            await browser.close()
    print(f"Stage 2 done (updated={updated}/{len(jobs)}).")


if __name__ == "__main__":
    client = create_supabase_from_env()
    failures = asyncio.run(run_discovery(client))
    asyncio.run(run_enrichment(client))
    if failures:
        raise RuntimeError(f"{failures} Zoho inserts failed")
