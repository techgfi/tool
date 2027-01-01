"""Shared runner for Oracle Cloud / Oracle HCM CandidateExperience sites."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
import threading
import time
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright
import requests

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scraper_utils import (
    USER_AGENT,
    clean_text,
    create_supabase_from_env,
    fetch_all_rows,
    fetch_sustain_companies,
    filter_boards_to_poll,
    html_to_text,
    is_sustainability_title,
    load_existing_urls,
    normalize_job_type,
    parse_posted_date,
    record_sustain_scrapes,
    retry_after_delay,
    upsert_jobs_batched,
)

BATCH_SIZE = 20
API_LIMIT = 100
MAX_DETAIL_WORKERS = 8
DELAY_SEC = 0.25
MAX_PAGES = 80
API_TIMEOUT = 45
API_RETRIES = 3

HEADERS = {"Accept": "application/json", "User-Agent": USER_AGENT}
_COOKIE_JAR_CACHE: dict[tuple[str, str], list[dict]] = {}
_CACHE_LOCK = threading.Lock()
_THREAD_LOCAL = threading.local()


def extract_site_info(jobs_page_url: str) -> tuple[str | None, str | None]:
    try:
        parsed = urlparse(jobs_page_url)
        parts = [p for p in parsed.path.split("/") if p]
        idx = parts.index("sites")
        if idx + 1 >= len(parts) or not parsed.netloc:
            return None, None
        return f"{parsed.scheme}://{parsed.netloc}", parts[idx + 1]
    except (ValueError, Exception):
        return None, None


def _thread_session(cache_key: tuple[str, str]) -> requests.Session:
    sessions = getattr(_THREAD_LOCAL, "sessions", None)
    if sessions is None:
        sessions = {}
        _THREAD_LOCAL.sessions = sessions
    session = sessions.get(cache_key)
    if session is None:
        session = requests.Session()
        session.headers.update(HEADERS)
        with _CACHE_LOCK:
            cookies = _COOKIE_JAR_CACHE.get(cache_key, [])
        for ck in cookies:
            session.cookies.set(
                ck["name"],
                ck["value"],
                domain=ck.get("domain", "").lstrip(".") or None,
                path=ck.get("path", "/"),
                secure=bool(ck.get("secure", False)),
            )
        sessions[cache_key] = session
    return session


def _probe_plain_api(api_base: str, site_name: str) -> bool:
    test_url = (
        f"{api_base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
        f"?onlyData=true&finder=findReqs;siteNumber={site_name},limit=1,offset=0"
    )
    try:
        resp = requests.get(test_url, headers=HEADERS, timeout=20)
        if resp.status_code != 200:
            return False
        data = resp.json()
        return isinstance(data, dict) and "items" in data
    except Exception:
        return False


def _seed_cookies(api_base: str, site_name: str) -> bool:
    host = urlparse(api_base).netloc
    cache_key = (host, site_name)
    with _CACHE_LOCK:
        if cache_key in _COOKIE_JAR_CACHE:
            return True

    # Try the direct JSON API first so healthy tenants skip launching Chromium.
    if _probe_plain_api(api_base, site_name):
        with _CACHE_LOCK:
            _COOKIE_JAR_CACHE[cache_key] = []
        return True

    cookies: list[dict] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            try:
                ui_url = f"{api_base}/hcmUI/CandidateExperience/en/sites/{site_name}"
                response = page.goto(ui_url, timeout=30000, wait_until="domcontentloaded")
                if not (response and response.status >= 400):
                    page.wait_for_timeout(2500)
                    clicked = False
                    for pattern in (r"All\s+Jobs", r"New\s+Jobs", r"Search\s+Jobs"):
                        lnk = page.locator("a, span, div", has_text=re.compile(pattern, re.IGNORECASE)).first
                        if lnk.count() > 0:
                            try:
                                lnk.scroll_into_view_if_needed()
                                lnk.click(timeout=5000)
                                page.wait_for_timeout(2500)
                                clicked = True
                                break
                            except Exception:
                                continue
                    if not clicked:
                        fallback = page.locator("a", has_text=re.compile(r"\(\d+\)")).first
                        if fallback.count() > 0:
                            try:
                                fallback.scroll_into_view_if_needed()
                                fallback.click(timeout=5000)
                                page.wait_for_timeout(2500)
                            except Exception:
                                pass
                    cookies = ctx.cookies()
            finally:
                browser.close()
    except Exception as exc:
        print(f"::warning::[Playwright] Oracle seed failed for {host}: {exc}")

    if cookies:
        with _CACHE_LOCK:
            _COOKIE_JAR_CACHE[cache_key] = cookies
        return True
    return False


def _api_get(url: str, api_base: str, site_name: str) -> dict | None:
    cache_key = (urlparse(api_base).netloc, site_name)
    session = _thread_session(cache_key)
    last_err = None
    for attempt in range(API_RETRIES):
        resp = None
        try:
            resp = session.get(url, timeout=API_TIMEOUT)
            if resp.status_code in (401, 403) and session.cookies:
                fallback = requests.get(url, headers=HEADERS, timeout=API_TIMEOUT)
                if fallback.status_code == 200:
                    session.cookies.clear()
                resp = fallback
            if resp.status_code in (400, 404, 410):
                print(f"::warning::[Oracle API error] {url.split('?', 1)[0]}: HTTP {resp.status_code}")
                return None
            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = RuntimeError(f"HTTP {resp.status_code}")
                if attempt < API_RETRIES - 1:
                    base = 2.0 if resp.status_code == 429 else 1.0
                    time.sleep(retry_after_delay(resp, attempt, base=base, cap=30.0))
                continue
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                return data
            raise ValueError("Unexpected non-object JSON response")
        except Exception as exc:
            last_err = exc
            if attempt < API_RETRIES - 1:
                time.sleep(retry_after_delay(resp, attempt, base=2.0, cap=30.0))
    print(f"::warning::[Oracle API error] {url.split('?', 1)[0]}: {type(last_err).__name__}: {str(last_err)[:160]}")
    return None


def _is_india_req(req: dict) -> bool:
    primary_cc = (req.get("PrimaryLocationCountry") or "").strip().upper()
    # An absent country can mean city-only data or a detail-only location.
    # Level 5 checks the resolved location before publishing.
    if not primary_cc or primary_cc == "IN":
        return True
    primary_loc = (req.get("PrimaryLocation") or "").lower()
    if re.search(r"\bindia\b", primary_loc):
        return True
    for sec in req.get("secondaryLocations") or []:
        if not isinstance(sec, dict):
            continue
        sec_cc = (sec.get("CountryCode") or "").strip().upper()
        sec_name = (sec.get("Name") or "").lower()
        if sec_cc == "IN" or re.search(r"\bindia\b", sec_name):
            return True
    return False


def _combine_description(detail: dict, fallback_short: str) -> str | None:
    parts = []
    for key in (
        "ExternalDescriptionStr",
        "ExternalResponsibilitiesStr",
        "ExternalQualificationsStr",
    ):
        text = html_to_text(detail.get(key))
        if text:
            parts.append(text)
    if parts:
        return "\n\n".join(parts)
    short = html_to_text(detail.get("ShortDescriptionStr") or fallback_short)
    return short or None


def _replace_netloc_us2_to_ocs(api_base: str) -> str:
    parsed = urlparse(api_base)
    return f"{parsed.scheme}://{parsed.netloc.lower().replace('.us2.', '.ocs.')}"


def scrape_company(
    target: dict,
    existing_urls: set[str],
    allow_ocs_fallback: bool = False,
    stats: dict | None = None,
) -> list[dict]:
    company_name = target["company"]
    jobs_page_url = target["url"]
    company_sustain_id = target["company_sustain_id"]
    print(f"\nProcessing: {company_name} ({jobs_page_url})")

    def _mark(status: str, api_err: int = 0, detail_err: int = 0):
        if stats is not None:
            stats["status"] = status
            stats["api_errors"] = api_err
            stats["detail_errors"] = detail_err

    api_base, site_name = extract_site_info(jobs_page_url)
    if not api_base or not site_name:
        print(f"::warning::[Oracle] Cannot parse Oracle URL for {company_name}: {jobs_page_url}")
        _mark("failed", api_err=1)
        return []

    can_ocs = allow_ocs_fallback and ".us2.oraclecloud" in urlparse(api_base).netloc.lower()
    ocs_base = _replace_netloc_us2_to_ocs(api_base) if can_ocs else None
    alive = False
    if _probe_plain_api(api_base, site_name):
        with _CACHE_LOCK:
            _COOKIE_JAR_CACHE[(urlparse(api_base).netloc, site_name)] = []
        alive = True
    elif ocs_base and _probe_plain_api(ocs_base, site_name):
        api_base = ocs_base
        with _CACHE_LOCK:
            _COOKIE_JAR_CACHE[(urlparse(api_base).netloc, site_name)] = []
        alive = True
    else:
        alive = _seed_cookies(api_base, site_name)
        if not alive and ocs_base:
            api_base = ocs_base
            alive = _seed_cookies(api_base, site_name)
    if not alive:
        print(f"::warning::[Oracle] Endpoint unresponsive for {company_name} ({jobs_page_url})")
        _mark("failed", api_err=1)
        return []

    site_number = site_name
    discovered = []
    seen_urls = set()
    seen_page_ids = set()
    offset = 0
    api_errors = 0
    detail_errors = 0
    truncated = False

    for page_idx in range(MAX_PAGES):
        list_url = (
            f"{api_base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
            f"?onlyData=true"
            f"&expand=requisitionList.workLocation,requisitionList.secondaryLocations"
            f"&finder=findReqs;siteNumber={site_number},"
            f"facetsList=LOCATIONS%3BWORK_LOCATIONS%3BWORKPLACE_TYPES%3BTITLES"
            f"%3BCATEGORIES%3BORGANIZATIONS%3BPOSTING_DATES,"
            f"limit={API_LIMIT},offset={offset},sortBy=POSTING_DATES_DESC"
        )
        data = _api_get(list_url, api_base, site_name)
        if data is None:
            api_errors += 1
            if offset == 0:
                print(f"::warning::Oracle API failed for {company_name} at offset 0")
                _mark("failed", api_err=api_errors)
                return []
            truncated = True
            print(f"::warning::Oracle API truncated for {company_name} at offset {offset}")
            break
        items = data.get("items") or []
        if not items:
            if offset > 0:
                truncated = True
                print(f"::warning::Oracle API truncated for {company_name} at offset {offset}")
            break
        top = items[0]
        if offset == 0 and top.get("SiteNumber"):
            site_number = top["SiteNumber"]
        req_list = top.get("requisitionList") or []
        total_count = top.get("TotalJobsCount")
        if not req_list:
            if offset > 0 and isinstance(total_count, int) and offset < total_count:
                truncated = True
                print(f"::warning::Oracle API empty page for {company_name} at offset {offset}/{total_count}")
            break

        page_new = 0
        for req in req_list:
            title = clean_text(req.get("Title"))
            job_id = str(req.get("Id") or "").strip()
            if job_id and job_id not in seen_page_ids:
                seen_page_ids.add(job_id)
                page_new += 1
            if not title or not job_id or not is_sustainability_title(title):
                continue
            if not _is_india_req(req):
                continue
            job_url = f"{api_base}/hcmUI/CandidateExperience/en/sites/{site_name}/job/{job_id}"
            if job_url in seen_urls or job_url in existing_urls:
                continue
            seen_urls.add(job_url)

            sec_india = [
                clean_text(s.get("Name"))
                for s in (req.get("secondaryLocations") or [])
                if isinstance(s, dict) and (
                    (s.get("CountryCode") or "").upper() == "IN"
                    or re.search(r"\bindia\b", (s.get("Name") or "").lower())
                )
            ]
            primary_loc = clean_text(req.get("PrimaryLocation"))
            location = primary_loc if re.search(r"\bindia\b", primary_loc.lower()) or (
                (req.get("PrimaryLocationCountry") or "").upper() == "IN"
            ) else (sec_india[0] if sec_india else primary_loc)

            discovered.append(
                {
                    "job_id": job_id,
                    "job_url": job_url,
                    "title": title,
                    "location": location,
                    "posted_date": parse_posted_date(req.get("PostedDate")),
                    "short_description": req.get("ShortDescriptionStr") or "",
                    "department": clean_text(req.get("Department")),
                    "organization": clean_text(req.get("Organization")),
                    "job_type": clean_text(req.get("JobType") or req.get("JobSchedule") or req.get("ContractType")),
                }
            )

        if page_new == 0:
            break
        # Advance by actual page size returned, in case the tenant caps limit below 100.
        offset += len(req_list)
        if isinstance(total_count, int) and total_count > 0 and offset >= total_count:
            break
        if page_idx == MAX_PAGES - 1 and (not isinstance(total_count, int) or offset < total_count):
            truncated = True
            print(f"::warning::[Oracle] Reached MAX_PAGES ({MAX_PAGES}) for {company_name} at offset {offset}/{total_count}")
        time.sleep(DELAY_SEC)

    print(f"  -> Phase 1: {len(discovered)} India sustainability jobs (total_seen={len(seen_page_ids)}).")
    if not discovered:
        _mark("partial" if truncated else ("ok" if seen_page_ids else "empty"), api_err=api_errors)
        return []

    def fetch_detail(job: dict) -> dict | None:
        detail_url = (
            f"{api_base}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
            f'?expand=all&onlyData=true&finder=ById;Id="{job["job_id"]}",siteNumber={site_number}'
        )
        detail_data = _api_get(detail_url, api_base, site_name)
        if detail_data is None:
            raise RuntimeError(f"Detail API failed for {job['job_url']}")
        items = detail_data.get("items") or []
        d = items[0] if items else {}
        description = _combine_description(d, job["short_description"])
        if not description:
            return None
        dept = clean_text(d.get("Organization")) or clean_text(d.get("Department")) or job["organization"] or job["department"] or None
        raw_jt = clean_text(d.get("JobType")) or job["job_type"]
        return {
            "company_sustain_id": company_sustain_id,
            "title": job["title"],
            "job_url": job["job_url"],
            "location": job["location"] or clean_text(d.get("PrimaryLocation")) or None,
            "department": dept,
            "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
            "published_date": job["posted_date"] or datetime.now(timezone.utc).date().isoformat(),
            "original_description": description,
            "is_active": True,
        }

    records = []
    with ThreadPoolExecutor(max_workers=MAX_DETAIL_WORKERS) as pool:
        futures = [pool.submit(fetch_detail, j) for j in discovered]
        for f in as_completed(futures):
            try:
                rec = f.result()
                if rec:
                    records.append(rec)
            except Exception as exc:
                detail_errors += 1
                print(f"::warning::[Oracle] Detail worker failed for {company_name}: {exc}")
    if discovered and not records and detail_errors == len(discovered):
        _mark("failed", api_err=api_errors, detail_err=detail_errors)
    elif truncated:
        _mark("partial", api_err=api_errors, detail_err=detail_errors)
    else:
        _mark("ok", api_err=api_errors, detail_err=detail_errors)
    return records


def run_oracle(ats_matcher, label: str, allow_ocs_fallback: bool = False):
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
            if r.get("jobs_page_url") and ats_matcher((r.get("ats_detected") or "").lower())
        ]
    )
    if not targets:
        print(f"No {label} companies found.")
        return
    print(f"Found {len(targets)} {label} companies.")

    existing_urls = load_existing_urls(supabase, "jobs_sustain")
    saved_total = 0
    failed_total = 0
    boards_ok = 0
    boards_empty = 0
    boards_failed = 0
    api_errors_total = 0
    detail_errors_total = 0
    observations = []
    for target in targets:
        info = {}
        started_at = datetime.now(timezone.utc).isoformat()
        try:
            company_records = scrape_company(
                target, existing_urls, allow_ocs_fallback=allow_ocs_fallback, stats=info
            )
        except Exception as exc:
            print(f"::warning::[Oracle] Unexpected error on {target['company']}: {exc}")
            company_records = []
            info = {"status": "failed", "api_errors": 1, "detail_errors": 0}
        finished_at = datetime.now(timezone.utc).isoformat()
        status = info.get("status", "failed")
        if status == "ok":
            boards_ok += 1
            scrape_status = "success"
        elif status == "empty":
            boards_empty += 1
            scrape_status = "empty"
        else:
            boards_failed += 1
            scrape_status = "failed"
        observations.append(
            {
                "url": target["url"],
                "company": target["company"],
                "company_sustain_id": target["company_sustain_id"],
                "status": scrape_status,
                "reason": status if scrape_status == "failed" else None,
                "started_at": started_at,
                "finished_at": finished_at,
            }
        )
        api_errors_total += info.get("api_errors", 0)
        detail_errors_total += info.get("detail_errors", 0)
        if company_records:
            s, fl = upsert_jobs_batched(supabase, "jobs_sustain", company_records, batch_size=BATCH_SIZE)
            saved_total += s
            failed_total += fl

    record_sustain_scrapes(supabase, observations, label=label)
    print(
        f"{label} done (boards_ok={boards_ok}, boards_empty={boards_empty}, boards_failed={boards_failed}, "
        f"api_errors={api_errors_total}, detail_errors={detail_errors_total}, saved={saved_total}, failed={failed_total})."
    )
    if failed_total:
        raise RuntimeError(f"{failed_total} {label} upserts failed")
    if boards_failed == len(targets):
        raise RuntimeError(f"All {boards_failed} {label} boards failed")
    if boards_failed:
        print(f"::warning::{boards_failed} of {len(targets)} {label} boards failed")
