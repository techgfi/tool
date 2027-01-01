import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sys
import threading
import time
from urllib.parse import urlparse
import uuid

from dotenv import load_dotenv
from playwright.async_api import async_playwright
from playwright.sync_api import sync_playwright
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
    normalize_scrape_rows,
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
    html_to_text,
    inspect_page_issue,
    inspect_page_issue_async,
    normalize_job_type,
    parse_posted_date,
    retry_call,
    safe_url,
    sanitize_log_url,
    smart_browser_location,
    smart_location,
)

load_dotenv()

JOBS_TABLE = "jobs"
SCRAPES_TABLE = "scrapes"
MAX_LOAD_MORE = 50
MAX_API_PAGES = 50
API_LIMIT = 100
STAGE2_CONCURRENCY = 10
MAX_PENDING_JOBS = 300
PENDING_DAYS = 90
_POSTING_ID_RE = re.compile(r"smartrecruiters\.com/[^/?#]+/(\d+)", re.IGNORECASE)
_THREAD_LOCAL = threading.local()


def _label(obj) -> str:
    return clean_text(obj.get("label")) if isinstance(obj, dict) else ""


def _extract_company_slug(ats_url: str) -> str | None:
    parsed = urlparse((ats_url or "").strip())
    if "smartrecruiters.com" not in parsed.netloc.lower():
        return None
    parts = [p for p in parsed.path.split("/") if p]
    return parts[0] if parts else None


def _extract_posting_id(job_url: str) -> str | None:
    m = _POSTING_ID_RE.search(job_url or "")
    return m.group(1) if m else None


def _thread_session() -> requests.Session:
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})
        _THREAD_LOCAL.session = session
    return session


def _get_json(url: str, retries: int = 3) -> dict | None:
    session = _thread_session()
    last_reason = None
    for attempt in range(retries):
        try:
            resp = session.get(url, timeout=20)
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, dict) else None
            last_reason = f"HTTP {resp.status_code}"
            if resp.status_code not in (429, 500, 502, 503, 504):
                break
        except Exception as exc:
            last_reason = type(exc).__name__
        if attempt < retries - 1:
            time.sleep(2**attempt)
    if last_reason:
        print(f"::warning::SmartRecruiters API request failed for {url.split('?', 1)[0]} ({last_reason})")
    return None


def _format_job_ad(job_ad: dict | None) -> str | None:
    if not isinstance(job_ad, dict):
        return None
    sections = job_ad.get("sections") if isinstance(job_ad.get("sections"), dict) else job_ad
    parts = []
    for key, heading in (
        ("companyDescription", "Company Description"),
        ("jobDescription", "Job Description"),
        ("qualifications", "Qualifications"),
        ("additionalInformation", "Additional Info"),
    ):
        sec = sections.get(key)
        raw_html = sec.get("text") if isinstance(sec, dict) else sec
        text = html_to_text(raw_html)
        if text:
            parts.append(f"{heading}\n{text}")
    return "\n\n".join(parts) or None


def fetch_via_api(ats_url: str, scrape_uuid: str) -> tuple[list[dict] | None, str]:
    slug = _extract_company_slug(ats_url)
    if not slug:
        return None, "fallback"
    jobs = []
    seen_ids = set()
    offset = 0
    truncated = False
    for page_idx in range(MAX_API_PAGES):
        payload = _get_json(
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit={API_LIMIT}&offset={offset}"
        )
        if payload is None or not isinstance(payload.get("content"), list):
            if offset == 0:
                return None, "fallback"
            print(f"::warning::SmartRecruiters API truncated for {slug} at offset {offset}")
            return jobs, "partial"
        content = payload["content"]
        if not content:
            break

        added = 0
        now_iso = datetime.now(timezone.utc).isoformat()
        for item in content:
            posting_id = str(item.get("id") or "").strip()
            title = clean_text(item.get("name"))
            if not posting_id or not title or posting_id in seen_ids:
                continue
            seen_ids.add(posting_id)
            added += 1
            emp_type = _label(item.get("typeOfEmployment"))
            dept = _label(item.get("department"))
            industry = _label(item.get("industry"))
            jobs.append(
                {
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "scrape_id": scrape_uuid,
                    "title": title,
                    "posting_id": posting_id,
                    "slug": slug,
                    "job_url": f"https://jobs.smartrecruiters.com/{slug}/{posting_id}",
                    "is_active": True,
                    "published_date": parse_posted_date(item.get("releasedDate")),
                    "job_type": normalize_job_type(emp_type) or (emp_type or None),
                    "department": dept or None,
                    "industry": industry or None,
                    "location": smart_location(item.get("location")),
                    "original_description": None,
                }
            )
        if added == 0:
            break
        offset += len(content)
        total = payload.get("totalFound")
        if isinstance(total, int) and offset >= total:
            break
        if page_idx == MAX_API_PAGES - 1 and (not isinstance(total, int) or offset < total):
            print(f"::warning::SmartRecruiters API reached MAX_API_PAGES ({MAX_API_PAGES}) for {slug} at offset {offset}")
            truncated = True
    return jobs, ("partial" if truncated else ("success" if jobs else "empty"))


def fetch_posting_detail_api(slug: str, posting_id: str, listing_location=None) -> dict | None:
    data = _get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting_id}")
    if not data:
        return None
    raw_jt = _label(data.get("typeOfEmployment"))
    posting_url = safe_url("", data.get("postingUrl"))
    return {
        "job_url": posting_url,
        "original_description": _format_job_ad(data.get("jobAd")),
        "location": smart_location(data.get("location"), listing_location),
        "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
        "department": _label(data.get("department")) or None,
        "industry": _label(data.get("industry")) or None,
        "published_date": parse_posted_date(data.get("releasedDate")),
    }


def _scrape_site_playwright(page, url: str, scrape_uuid: str) -> tuple[list[dict], str]:
    try:
        check_navigation(page.goto(url, timeout=45000, wait_until="domcontentloaded"))
        try:
            page.wait_for_selector("div.openings-body", timeout=15000)
        except Exception:
            reason, title = inspect_page_issue(page, board=True)
            if reason == "empty":
                return [], "empty"
            print(f"::warning::SmartRecruiters board failed ({reason}, title={title!r}): {url}")
            return [], "failed"

        for _ in range(MAX_LOAD_MORE):
            more = page.locator("a.js-more, button.js-more, button:has-text('Show more')").first
            if more.count() == 0 or not more.is_visible() or not more.is_enabled():
                break
            before = page.locator("li.opening-job").count()
            try:
                more.click(timeout=5000)
                page.wait_for_timeout(1500)
            except Exception:
                break
            if page.locator("li.opening-job").count() <= before:
                break

        jobs_collected = []
        items = page.locator("li.opening-job")
        now_iso = datetime.now(timezone.utc).isoformat()
        for i in range(items.count()):
            job = items.nth(i)
            title_el = job.locator("h4.job-title").first
            link_el = job.locator("a.details").first
            type_el = job.locator("p.job-desc span").first
            if title_el.count() == 0 or link_el.count() == 0:
                continue
            title = clean_text(title_el.inner_text())
            job_url = safe_url(page.url, link_el.get_attribute("href"))
            if not title or not job_url:
                continue
            jtype = clean_text(type_el.inner_text()) if type_el.count() > 0 else ""
            jobs_collected.append(
                {
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "scrape_id": scrape_uuid,
                    "title": title,
                    "job_url": job_url,
                    "is_active": True,
                    "published_date": None,
                    "job_type": normalize_job_type(jtype) or (jtype or None),
                    "department": None,
                    "industry": None,
                    "location": None,
                    "original_description": None,
                }
            )
        return jobs_collected, ("success" if jobs_collected else "empty")
    except Exception as exc:
        print(f"Playwright error on {url}: {exc}")
        return [], "failed"


def _load_existing_smartrecruiters_keys(supabase) -> tuple[set[str], set[str]]:
    """Return (existing_urls, existing_numeric_posting_ids) to match slugged & bare URLs."""
    rows = fetch_all_rows(
        lambda: supabase.table(JOBS_TABLE)
        .select("job_url, scrapes!inner(ats_website!inner(ats_name))")
        .ilike("scrapes.ats_website.ats_name", "%smartrecruiters%")
        .order("id")
    )
    urls = {r["job_url"] for r in rows if r.get("job_url")}
    ids = {pid for u in urls if (pid := _extract_posting_id(u))}
    return urls, ids


def _insert_jobs(supabase, jobs: list[dict]) -> int:
    return insert_new_jobs(supabase, jobs)


def run_discovery(supabase) -> int:
    start = time.time()
    companies = fetch_all_rows(
        lambda: supabase.table("ats_website").select("id, ats_name, ats_url, poll_frequency").order("id")
    )
    companies = apply_poll_holds(supabase, companies, "jobs")
    sr_companies = filter_boards_to_poll(
        [c for c in companies if str(c.get("ats_name") or "").strip().lower() == "smartrecruiters"]
    )
    print(f"Found {len(sr_companies)} SmartRecruiters companies.")
    if not sr_companies:
        return 0

    existing_urls, existing_ids = _load_existing_smartrecruiters_keys(supabase)
    all_scrapes = []
    api_new = []
    pw_jobs = []
    pw_pending = []
    seen_ids = set()

    for row in sr_companies:
        ats_url = row.get("ats_url")
        if not ats_url:
            continue
        scrape_uuid = str(uuid.uuid4())
        now_iso = datetime.now(timezone.utc).isoformat()
        api_jobs, status = fetch_via_api(ats_url, scrape_uuid)
        if api_jobs is not None:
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
            for j in api_jobs:
                pid = j["posting_id"]
                if pid in existing_ids or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                api_new.append(j)
        else:
            pw_pending.append((row, scrape_uuid, now_iso))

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
                    for j in jobs:
                        pid = _extract_posting_id(j["job_url"])
                        if j["job_url"] in existing_urls or (pid and (pid in existing_ids or pid in seen_ids)):
                            continue
                        if pid:
                            seen_ids.add(pid)
                        pw_jobs.append(j)
            finally:
                browser.close()

    if all_scrapes:
        rows = normalize_scrape_rows(all_scrapes)
        retry_call(lambda: supabase.table(SCRAPES_TABLE).upsert(rows).execute())

    # Enrich new API postings in parallel first so canonical postingUrl and descriptions land in one pass.
    enriched_api = []
    if api_new:
        def _enrich_one(item: dict) -> dict:
            slug = item.pop("slug")
            pid = item.pop("posting_id")
            detail = fetch_posting_detail_api(slug, pid, item.get("location"))
            if detail:
                if detail.get("job_url"):
                    item["job_url"] = detail["job_url"]
                for key in ("original_description", "location", "job_type", "department", "industry", "published_date"):
                    if detail.get(key):
                        item[key] = detail[key]
            if item.get("original_description") and not item.get("published_date"):
                item["published_date"] = resolve_published_date(None, None, item.get("created_at"))
            return item

        with ThreadPoolExecutor(max_workers=8) as pool:
            future_map = {pool.submit(_enrich_one, j): j for j in api_new}
            for f in as_completed(future_map):
                orig = future_map[f]
                try:
                    rec = f.result()
                except Exception as exc:
                    print(f"::warning::SmartRecruiters detail enrich failed for {orig.get('job_url')}: {exc}")
                    rec = orig
                    rec.pop("slug", None)
                    rec.pop("posting_id", None)
                if rec["job_url"] not in existing_urls:
                    enriched_api.append(rec)

    new_jobs = enriched_api + pw_jobs
    print(f"Inserting {len(new_jobs)} new SmartRecruiters jobs.")
    failed = _insert_jobs(supabase, new_jobs)
    check_discovery(all_scrapes)
    print(f"Stage 1 done in {time.time() - start:.1f}s (inserted={len(new_jobs) - failed}, failed={failed})")
    return failed


def fetch_pending_jobs(supabase) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PENDING_DAYS)).isoformat()
    return select_pending_jobs(
        lambda: supabase.table(JOBS_TABLE)
        .select(
            "id, job_url, location, job_type, department, industry, published_date, created_at, updated_at, "
            "scrapes!inner(ats_website!inner(ats_name))"
        )
        .eq("is_active", True)
        .is_("original_description", "null")
        .gte("created_at", cutoff)
        .ilike("scrapes.ats_website.ats_name", "%smartrecruiters%"),
        MAX_PENDING_JOBS,
    )


async def _extract_details_playwright(page) -> dict:
    data = {
        "original_description": None,
        "location": None,
        "job_type": None,
        "department": None,
        "industry": None,
        "published_date": None,
    }
    posting = extract_jsonld_jobposting(await page.content())
    if posting:
        data["published_date"] = parse_posted_date(posting.get("datePosted"))
        if posting.get("description"):
            data["original_description"] = html_to_text(posting["description"])
        emp = posting.get("employmentType")
        if isinstance(emp, list):
            emp = emp[0] if emp else None
        if emp:
            raw_emp = str(emp)
            data["job_type"] = normalize_job_type(raw_emp) or raw_emp

    if not data["original_description"]:
        parts = []
        for sec_id, heading in (
            ("#st-companyDescription .wysiwyg", "Company Description"),
            ("#st-jobDescription .wysiwyg", "Job Description"),
            ("#st-qualifications .wysiwyg", "Qualifications"),
            ("#st-additionalInformation .wysiwyg", "Additional Info"),
        ):
            el = page.locator(sec_id).first
            if await el.count() > 0:
                text = clean_text(await el.inner_text())
                if text:
                    parts.append(f"{heading}\n{text}")
        if parts:
            data["original_description"] = "\n\n".join(parts)
        else:
            el_gen = page.locator('[itemprop="description"]').first
            if await el_gen.count() > 0:
                data["original_description"] = clean_text(await el_gen.inner_text())

    loc_el = page.locator(".c-spl-job-location__place").first
    if await loc_el.count() > 0:
        data["location"] = clean_text(await loc_el.inner_text())
    else:
        meta_loc = page.locator('li[itemprop="jobLocation"]').first
        if await meta_loc.count() > 0:
            data["location"] = clean_text((await meta_loc.inner_text()).replace("Location", ""))
    if not data["job_type"]:
        type_el = page.locator('[itemprop="employmentType"]').first
        if await type_el.count() > 0:
            raw_jt = clean_text(await type_el.inner_text())
            data["job_type"] = normalize_job_type(raw_jt) or (raw_jt or None)
    ind_meta = page.locator('meta[itemprop="industry"]').first
    if await ind_meta.count() > 0:
        data["industry"] = clean_text(await ind_meta.get_attribute("content")) or None
    if not data["published_date"]:
        date_meta = page.locator('meta[itemprop="datePosted"]').first
        if await date_meta.count() > 0:
            data["published_date"] = parse_posted_date(await date_meta.get_attribute("content"))
    return data


async def run_enrichment(supabase):
    jobs = fetch_pending_jobs(supabase)
    if not jobs:
        print("No SmartRecruiters jobs pending enrichment.")
        return
    print(f"Enriching {len(jobs)} pending SmartRecruiters jobs...")
    batch = EnrichmentBatch(supabase, len(jobs))

    def _try_api(job: dict):
        m = re.search(r"smartrecruiters\.com/([^/?#]+)/([^/?#]+)", job["job_url"], re.IGNORECASE)
        if not m:
            return None
        raw_id = m.group(2)
        num_m = re.match(r"^(\d+)(?:-|$)", raw_id)
        return fetch_posting_detail_api(m.group(1), num_m.group(1) if num_m else raw_id, job.get("location"))

    pw_jobs = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        future_map = {pool.submit(_try_api, j): j for j in jobs}
        for f in as_completed(future_map):
            job = future_map[f]
            try:
                detail = f.result()
            except Exception as exc:
                print(f"::warning::SmartRecruiters API detail failed for {job['job_url']}: {exc}")
                pw_jobs.append(job)
                continue
            if detail and detail.get("original_description"):
                payload = {
                    "original_description": detail["original_description"],
                    "location": detail.get("location") or job.get("location"),
                    "job_type": detail.get("job_type") or job.get("job_type"),
                    "department": detail.get("department") or job.get("department"),
                    "industry": detail.get("industry") or job.get("industry"),
                    "published_date": resolve_published_date(
                        detail.get("published_date"), job.get("published_date"), job.get("created_at")
                    ),
                }
                await batch.save(job["id"], payload)
            else:
                pw_jobs.append(job)

    if pw_jobs:
        sem = asyncio.Semaphore(STAGE2_CONCURRENCY)
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(user_agent=USER_AGENT)
            await context.route("**/*", block_non_essential_resources_async)

            async def worker(job):
                async with sem:
                    page = await context.new_page()
                    try:
                        await open_pending_job(page, job["job_url"], timeout=45000)
                        scraped = await _extract_details_playwright(page)
                        if not scraped["original_description"]:
                            reason, title = await inspect_page_issue_async(page, board=False)
                            if reason == "timeout":
                                reason = "empty_or_short_description"
                            await batch.skip(job, reason, detail=f"final={sanitize_log_url(page.url)}, title={title!r}")
                            return
                        payload = {
                            "original_description": scraped["original_description"],
                            "location": smart_browser_location(job.get("location"), scraped.get("location")),
                            "job_type": scraped.get("job_type") or job.get("job_type"),
                            "department": scraped.get("department") or job.get("department"),
                            "industry": scraped.get("industry") or job.get("industry"),
                            "published_date": resolve_published_date(
                                scraped.get("published_date"), job.get("published_date"), job.get("created_at")
                            ),
                        }
                        await batch.save(job["id"], payload)
                    finally:
                        await page.close()

            try:
                await batch.run_workers(pw_jobs, worker)
            finally:
                await browser.close()

    batch.finish()


if __name__ == "__main__":
    client = create_supabase_from_env()
    failures = run_discovery(client)
    asyncio.run(run_enrichment(client))
    if failures:
        raise RuntimeError(f"{failures} SmartRecruiters inserts failed")
