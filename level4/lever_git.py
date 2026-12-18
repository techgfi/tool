import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import time
from urllib.parse import urlparse
import uuid

from dotenv import load_dotenv
from playwright.async_api import async_playwright
from playwright.sync_api import sync_playwright
import requests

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
STAGE2_CONCURRENCY = 8
API_LIMIT = 100
MAX_API_PAGES = 50
MAX_PENDING_JOBS = 300
PENDING_DAYS = 90


def _parse_lever_board(ats_url: str) -> tuple[str, str] | None:
    parsed = urlparse((ats_url or "").strip())
    host = parsed.netloc.lower()
    if "lever.co" not in host:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None
    api_host = "api.eu.lever.co" if (".eu." in host or host.startswith("eu.")) else "api.lever.co"
    return api_host, parts[0]


def _format_lever_description(posting: dict) -> str | None:
    sections = []
    main = clean_text(posting.get("descriptionPlain") or html_to_text(posting.get("description")))
    if main:
        sections.append(main)
    for lst in posting.get("lists") or []:
        if not isinstance(lst, dict):
            continue
        heading = clean_text(lst.get("text"))
        body = html_to_text(lst.get("content"))
        if body:
            sections.append(f"{heading}\n{body}" if heading else body)
    extra = clean_text(posting.get("additionalPlain") or html_to_text(posting.get("additional")))
    if extra:
        sections.append(extra)
    return "\n\n".join(sections) or None


def _get_json_list(session: requests.Session, url: str, params: dict, retries: int = 3):
    for attempt in range(retries):
        try:
            resp = session.get(url, params=params, timeout=25)
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, list) else None
            if resp.status_code not in (429, 500, 502, 503, 504):
                return None
        except Exception:
            pass
        if attempt < retries - 1:
            time.sleep(2**attempt)
    return None


def fetch_lever_api(session: requests.Session, ats_url: str, scrape_uuid: str) -> tuple[list[dict] | None, str]:
    board = _parse_lever_board(ats_url)
    if not board:
        return None, "fallback"
    api_host, slug = board
    hosts = [api_host, "api.lever.co" if "eu" in api_host else "api.eu.lever.co"]
    postings = []
    chosen_host = None

    for candidate in hosts:
        first = _get_json_list(
            session, f"https://{candidate}/v0/postings/{slug}", {"mode": "json", "limit": API_LIMIT, "skip": 0}
        )
        if first is not None:
            chosen_host = candidate
            postings.extend(first)
            break
    if chosen_host is None:
        return None, "fallback"

    truncated = False
    skip = len(postings)
    if len(postings) == API_LIMIT:
        for _ in range(MAX_API_PAGES - 1):
            page = _get_json_list(
                session,
                f"https://{chosen_host}/v0/postings/{slug}",
                {"mode": "json", "limit": API_LIMIT, "skip": skip},
            )
            if page is None:
                print(f"::warning::Lever API truncated for {slug} at skip {skip}")
                truncated = True
                break
            if not page:
                break
            postings.extend(page)
            if len(page) < API_LIMIT:
                break
            skip += len(page)

    now_iso = datetime.now(timezone.utc).isoformat()
    jobs = []
    for post in postings:
        if not isinstance(post, dict):
            continue
        title = clean_text(post.get("text"))
        job_url = (post.get("hostedUrl") or "").strip()
        if not title or not job_url.startswith("http"):
            continue
        cats = post.get("categories") if isinstance(post.get("categories"), dict) else {}
        created_ms = post.get("createdAt")
        published_date = None
        if isinstance(created_ms, (int, float)):
            published_date = datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc).date().isoformat()

        location = cats.get("location")
        if not location and isinstance(cats.get("allLocations"), list):
            location = ", ".join(str(x) for x in cats["allLocations"] if x)
        workplace = clean_text(post.get("workplaceType"))
        if workplace.lower() == "remote" and location and "remote" not in str(location).lower():
            location = f"Remote, {location}"
        elif workplace.lower() == "remote" and not location:
            location = "Remote"

        raw_jt = clean_text(cats.get("commitment"))
        jobs.append(
            {
                "created_at": now_iso,
                "updated_at": now_iso,
                "scrape_id": scrape_uuid,
                "title": title,
                "job_url": job_url,
                "is_active": True,
                "published_date": published_date,
                "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
                "department": clean_text(cats.get("department") or cats.get("team")) or None,
                "location": clean_text(location) or None,
                "original_description": _format_lever_description(post),
            }
        )
    return jobs, ("partial" if truncated else ("success" if jobs else "empty"))


def _scrape_site_playwright(page, url: str, scrape_uuid: str) -> tuple[list[dict], str]:
    try:
        page.goto(url, timeout=45000, wait_until="domcontentloaded")
        try:
            page.wait_for_selector("div.posting a.posting-title", timeout=15000)
        except Exception:
            return [], "empty"
        jobs = []
        now_iso = datetime.now(timezone.utc).isoformat()
        items = page.locator("div.posting")
        for i in range(items.count()):
            job = items.nth(i)
            link_el = job.locator("a.posting-title").first
            if link_el.count() == 0:
                continue
            title_el = link_el.locator('h5[data-qa="posting-name"]').first
            job_url = safe_url(page.url, link_el.get_attribute("href"))
            title = clean_text(title_el.inner_text()) if title_el.count() > 0 else ""
            if not title or not job_url:
                continue
            type_el = job.locator("span.commitment").first
            loc_el = job.locator("span.location").first
            raw_jt = clean_text(type_el.inner_text()) if type_el.count() > 0 else ""
            jobs.append(
                {
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "scrape_id": scrape_uuid,
                    "title": title,
                    "job_url": job_url,
                    "is_active": True,
                    "published_date": None,
                    "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
                    "department": None,
                    "location": clean_text(loc_el.inner_text()) if loc_el.count() > 0 else None,
                    "original_description": None,
                }
            )
        return jobs, ("success" if jobs else "empty")
    except Exception as exc:
        print(f"Playwright error on {url}: {exc}")
        return [], "failed"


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


def run_discovery(supabase) -> int:
    start = time.time()
    companies = fetch_all_rows(
        lambda: supabase.table("ats_website").select("id, ats_name, ats_url").order("id")
    )
    lever_companies = [c for c in companies if str(c.get("ats_name") or "").strip().lower() == "lever"]
    print(f"Found {len(lever_companies)} Lever companies.")

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    all_scrapes = []
    all_jobs = []
    pw_pending = []

    for row in lever_companies:
        ats_url = row.get("ats_url")
        if not ats_url:
            continue
        scrape_uuid = str(uuid.uuid4())
        now_iso = datetime.now(timezone.utc).isoformat()
        jobs, status = fetch_lever_api(session, ats_url, scrape_uuid)
        if jobs is None:
            pw_pending.append((row, scrape_uuid, now_iso))
            continue
        all_scrapes.append(
            {
                "id": scrape_uuid,
                "ats_website_id": row["id"],
                "status": status,
                "created_at": now_iso,
                "updated_at": now_iso,
                "finished_at": now_iso,
            }
        )
        all_jobs.extend(jobs)

    if pw_pending:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(user_agent=USER_AGENT)
            context.route("**/*", block_non_essential_resources)
            page = context.new_page()
            try:
                for row, scrape_uuid, now_iso in pw_pending:
                    jobs, status = _scrape_site_playwright(page, row["ats_url"], scrape_uuid)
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


def _update_job(supabase, job_id, payload: dict):
    clean_payload = {k: v for k, v in payload.items() if v is not None and v != ""}
    if not clean_payload:
        return
    clean_payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    retry_call(lambda: supabase.table(JOBS_TABLE).update(clean_payload).eq("id", job_id).execute())


async def _extract_details_playwright(page) -> dict:
    data = {
        "original_description": None,
        "location": None,
        "department": None,
        "job_type": None,
        "published_date": None,
    }
    posting = extract_jsonld_jobposting(await page.content())
    if posting:
        data["published_date"] = parse_posted_date(posting.get("datePosted"))
        if posting.get("description"):
            data["original_description"] = html_to_text(posting["description"])

    if not data["original_description"]:
        desc_el = page.locator('div.section.page-centered[data-qa="job-description"]').first
        if await desc_el.count() > 0:
            data["original_description"] = clean_text(await desc_el.inner_text())

    for field, sel in (
        ("location", "div.posting-headline div.posting-category.location"),
        ("department", "div.posting-headline div.posting-category.department"),
        ("job_type", "div.posting-headline div.posting-category.commitment"),
    ):
        el = page.locator(sel).first
        if await el.count() > 0:
            data[field] = clean_text(await el.inner_text()).replace("/", " ").strip() or None

    info_items = page.locator('ul.posting-requirements li, [data-qa="job-info"] li')
    for i in range(await info_items.count()):
        item = info_items.nth(i)
        lbl = item.locator("h5, .posting-category-title").first
        val = item.locator("span, .posting-category-value").first
        if await lbl.count() == 0 or await val.count() == 0:
            continue
        label = clean_text(await lbl.inner_text()).lower()
        value = clean_text(await val.inner_text())
        if ("date" in label or "opened" in label) and not data["published_date"]:
            data["published_date"] = parse_posted_date(value)
        elif ("team" in label or "department" in label) and not data["department"]:
            data["department"] = value or None
        elif "location" in label and not data["location"]:
            data["location"] = value or None
        elif ("employment" in label or "commitment" in label) and not data["job_type"]:
            data["job_type"] = value or None
    return data


async def backfill_pending(supabase):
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
        .ilike("scrapes.ats_website.ats_name", "%lever%")
        .order("id", desc=True)
        .limit(MAX_PENDING_JOBS)
        .execute()
    )
    jobs = res.data or []
    if not jobs:
        print("No legacy Lever jobs pending enrichment.")
        return
    print(f"Backfilling {len(jobs)} pending Lever jobs...")
    sem = asyncio.Semaphore(STAGE2_CONCURRENCY)
    updated = 0

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", block_non_essential_resources_async)

        async def worker(job):
            nonlocal updated
            async with sem:
                page = await context.new_page()
                try:
                    await page.goto(job["job_url"], timeout=45000, wait_until="domcontentloaded")
                    try:
                        await page.wait_for_selector(
                            'div.section.page-centered[data-qa="job-description"]', timeout=8000
                        )
                    except Exception:
                        pass
                    scraped = await _extract_details_playwright(page)
                    if not scraped["original_description"]:
                        return
                    payload = {
                        "original_description": scraped["original_description"],
                        "location": scraped.get("location") or job.get("location"),
                        "job_type": normalize_job_type(scraped.get("job_type")) or job.get("job_type"),
                        "department": scraped.get("department") or job.get("department"),
                        "published_date": scraped.get("published_date") or job.get("published_date"),
                    }
                    # Use UPDATE (not partial upsert) so NOT NULL columns aren't violated.
                    await asyncio.to_thread(_update_job, supabase, job["id"], payload)
                    updated += 1
                except Exception as exc:
                    print(f"Failed ID {job['id']}: {exc}")
                finally:
                    await page.close()

        try:
            await asyncio.gather(*(worker(j) for j in jobs))
        finally:
            await browser.close()
    print(f"Backfill done (updated={updated}/{len(jobs)}).")


if __name__ == "__main__":
    client = create_supabase_from_env()
    failures = run_discovery(client)
    asyncio.run(backfill_pending(client))
    if failures:
        raise RuntimeError(f"{failures} Lever inserts failed")
