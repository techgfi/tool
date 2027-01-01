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
from zoho_detail import parse_detail as _parse_detail_soup
from scraper_utils import (
    ACCESS_ISSUE_REASONS,
    PageGone,
    USER_AGENT,
    block_non_essential_resources_async,
    clean_text,
    create_supabase_from_env,
    dedupe_by_url,
    fetch_all_rows,
    inspect_page_issue_async,
    normalize_job_type,
    parse_experience_range,
    parse_posted_date,
    requisition,
    retry_call,
    safe_url,
    zoho_board_state,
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


_thread_local = threading.local()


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
        print(f"::warning::Zoho HTTP failed for {url.split('?', 1)[0]} ({last_reason})")
    return None


def save_scrapes_and_jobs(supabase, scrapes: list[dict], jobs: list[dict]) -> int:
    if scrapes:
        retry_call(lambda: supabase.table(SCRAPES_TABLE).upsert(scrapes).execute())
    return insert_new_jobs(supabase, jobs)


async def _fetch_html_pw(context, url: str, wait_ms: int = 2000, *, job_detail=False) -> str | None:
    page = await context.new_page()
    try:
        if job_detail:
            await open_pending_job(page, url, timeout=45000)
        else:
            check_navigation(await page.goto(url, timeout=45000, wait_until="domcontentloaded"))
        await page.wait_for_timeout(wait_ms)
        if not job_detail:
            reason, _ = await inspect_page_issue_async(page, board=True)
            if reason in ACCESS_ISSUE_REASONS:
                print(f"::warning::Zoho board blocked ({reason}): {url.split('?', 1)[0]}")
                return None
        return await page.content()
    except PageGone:
        raise
    except Exception as exc:
        print(f"Playwright error on {url.split('?', 1)[0]}: {exc}")
        return None
    finally:
        await page.close()


def recover_missing_dates(supabase, live_jobs):
    """Only use dates supplied by a currently listed Zoho requisition."""
    live = {}
    for job in live_jobs:
        key = requisition(job.get("job_url"))
        if key and key[0] == "zoho":
            live[key] = job["job_url"]
    if not live:
        return
    rows = fetch_all_rows(
        lambda: supabase.table(JOBS_TABLE).select("id,job_url")
        .eq("is_active", True).is_("published_date", "null")
        .not_.is_("original_description", "null")
        .ilike("job_url", "https://%.zohorecruit.%").order("id", desc=True)
    )
    dates = {}
    recovered = set()
    attempts = 0
    for row in rows:
        key = requisition(row["job_url"])
        if key not in live:
            continue
        if key not in dates:
            if len(recovered) >= 10 or attempts >= 30:
                continue
            attempts += 1
            url = live[key]
            html = _http_get_html(url, 10, retries=1)
            fields = _parse_detail_soup(BeautifulSoup(html or "", "html.parser"))
            value = parse_posted_date(fields["posted"], prefer_day_first=_prefer_day_first(url))
            dates[key] = resolve_published_date(value, None, None) if fields["description"] else None
            if dates[key]:
                recovered.add(key)
        if dates[key]:
            retry_call(
                lambda r=row, d=dates[key]: supabase.table(JOBS_TABLE)
                .update({"published_date": d}).eq("id", r["id"]).eq("job_url", r["job_url"])
                .eq("is_active", True).is_("published_date", "null").execute()
            )


async def run_discovery(supabase, live_jobs=None) -> int:
    start = time.time()
    companies = fetch_all_rows(
        lambda: supabase.table("ats_website").select("id, ats_name, ats_url, poll_frequency").order("id")
    )
    companies = apply_poll_holds(supabase, companies, "jobs")
    zoho_companies = filter_boards_to_poll(
        [c for c in companies if str(c.get("ats_name") or "").strip().lower() == "zoho recruit"]
    )
    print(f"Found {len(zoho_companies)} Zoho Recruit companies.")
    if not zoho_companies:
        return 0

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
                state = "shell"
                html = await asyncio.to_thread(_http_get_html, url, 15)
                if html:
                    soup = BeautifulSoup(html, "html.parser")
                    state = zoho_board_state(soup)
                    jobs = _parse_listing_soup(soup, url, scrape_uuid)
                status = "empty" if (html is not None and state != "challenge") else "failed"
                if jobs:
                    status = "success"
                elif state != "rendered":
                    pw_html = await _fetch_html_pw(context, url, wait_ms=2500)
                    if pw_html is not None:
                        jobs = _parse_listing_soup(BeautifulSoup(pw_html, "html.parser"), url, scrape_uuid)
                        status = "success" if jobs else "empty"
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
    check_discovery(all_scrapes)
    if live_jobs is not None:
        live_jobs.extend(all_jobs)
    print(f"Stage 1 done in {time.time() - start:.1f}s (discovered={len(all_jobs)}, insert_failed={failed})")
    return failed


async def run_enrichment(supabase):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PENDING_DAYS)).isoformat()
    jobs = select_pending_jobs(
        lambda: supabase.table(JOBS_TABLE)
        .select("id, job_url, published_date, created_at, updated_at, scrapes!inner(ats_website!inner(ats_name))")
        .eq("is_active", True)
        .is_("original_description", "null")
        .gte("created_at", cutoff)
        .ilike("scrapes.ats_website.ats_name", "zoho recruit"),
        MAX_PENDING_JOBS,
    )
    if not jobs:
        print("No pending Zoho Recruit jobs.")
        return
    print(f"Enriching {len(jobs)} Zoho Recruit jobs...")
    batch = EnrichmentBatch(supabase, len(jobs))

    sem = asyncio.Semaphore(CONCURRENCY)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", block_non_essential_resources_async)

        async def worker(job):
            url = job.get("job_url")
            job_id = job.get("id")
            if not url or not str(url).startswith("http"):
                await batch.skip(job, "invalid_url")
                return
            async with sem:
                details = None
                pw_html = None
                html = await asyncio.to_thread(_http_get_html, url, 20)
                if html:
                    details = _parse_detail_soup(BeautifulSoup(html, "html.parser"))
                # Fall back to Playwright whenever the description is missing, not just when title is absent.
                if not details or not details["description"]:
                    pw_html = await _fetch_html_pw(context, url, wait_ms=1500, job_detail=True)
                    if pw_html:
                        details = _parse_detail_soup(BeautifulSoup(pw_html, "html.parser"))
                if not details or not details["description"]:
                    if html is None and pw_html is None:
                        reason = "fetch_failed"
                    elif pw_html is None:
                        reason = "pw_unavailable_empty_description"
                    else:
                        reason = "empty_or_short_description"
                    await batch.skip(job, reason)
                    return

                min_exp, max_exp = parse_experience_range(details["experience"])
                posted = parse_posted_date(details["posted"], prefer_day_first=_prefer_day_first(url))
                payload = {
                    "title": details["title"] or None,
                    "original_description": details["description"],
                    "job_type": normalize_job_type(details["job_type"]) or (details["job_type"] or None),
                    "published_date": resolve_published_date(
                        posted, job.get("published_date"), job.get("created_at")
                    ),
                    "min_exp": min_exp,
                    "max_exp": max_exp,
                    "location": details["raw_location"] or None,
                    "department": details["department"] or None,
                    "industry": details["industry"] or None,
                }
                await batch.save(job_id, payload)

        try:
            await batch.run_workers(jobs, worker)
        finally:
            await browser.close()
    batch.finish()


if __name__ == "__main__":
    client = create_supabase_from_env()
    live_jobs = []
    failures = asyncio.run(run_discovery(client, live_jobs))
    asyncio.run(run_enrichment(client))
    recover_missing_dates(client, live_jobs)
    if failures:
        raise RuntimeError(f"{failures} Zoho inserts failed")
