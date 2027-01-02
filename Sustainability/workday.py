import asyncio
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import random
import re
import socket
import sys
import threading
import time
from urllib.parse import urlparse

from dotenv import load_dotenv
from playwright.async_api import async_playwright
from playwright.sync_api import sync_playwright
import requests

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from location_utils import offline_india_check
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
    html_to_text,
    inspect_page_issue,
    is_sustainability_title,
    load_existing_urls,
    normalize_job_type,
    parse_posted_date,
    record_sustain_scrapes,
    retry_after_delay,
    safe_url,
    sanitize_log_url,
    SustainabilityBatch,
    upsert_jobs_batched,
)

load_dotenv()

SEARCH_KEYWORD = "india"
CONCURRENCY = 5
BATCH_SIZE = 20
MAX_PAGES = 60
CXS_LIMIT = 20
CXS_TIMEOUT = 20
CXS_RETRIES = 4
CXS_PAGE_DELAY = 0.25
CXS_BOARD_DELAY = 1.0
CXS_RETRY_AFTER_CAP = 30.0
CXS_COOLDOWN_BASE = 20.0
CXS_COOLDOWN_CAP = 60.0
CXS_MAX_TOTAL_COOLDOWN = 480.0
CXS_DETAIL_CONCURRENCY = 1
_LOCALE_PREFIX_RE = re.compile(r"^/[a-z]{2}(?:-[A-Za-z]{2})?(?=/|$)")
_THREAD_LOCAL = threading.local()


def _parse_retry_after(response) -> float | None:
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        raw = headers.get("retry-after")
    if raw is None:
        return None
    text = str(raw).strip()
    try:
        parsed = float(text)
        return max(0.0, parsed) if parsed == parsed else None
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _canonical_workday_key(url: str) -> tuple[str, str] | None:
    """Normalize Workday URLs so CXS and Playwright paths dedupe identically."""
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None
    if not parsed.netloc:
        return None
    path = _LOCALE_PREFIX_RE.sub("", parsed.path or "").rstrip("/").lower()
    return parsed.netloc.lower(), path


def _parse_workday_url(url: str) -> tuple[str, str, str] | None:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None
    host = (parsed.netloc or "").lower()
    if not host.endswith(".myworkdayjobs.com") or parsed.scheme not in ("http", "https"):
        return None
    tenant = host.split(".", 1)[0]
    parts = [p for p in parsed.path.split("/") if p]
    if parts and re.fullmatch(r"[a-z]{2}(?:-[A-Za-z]{2})?", parts[0]):
        parts = parts[1:]
    if not tenant or not parts:
        return None
    return f"{parsed.scheme}://{host}", tenant, parts[0]


def _cxs_session() -> requests.Session:
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        _THREAD_LOCAL.session = session
    return session


def _is_dns_error(exc: Exception) -> bool:
    if not isinstance(exc, (requests.exceptions.ConnectionError, socket.gaierror)):
        return False
    text = f"{type(exc).__name__} {exc!r}".lower()
    return any(tok in text for tok in (
        "gaierror", "nameresolutionerror", "failed to resolve",
        "name or service not known", "nodename nor servname",
        "getaddrinfo failed", "temporary failure in name resolution",
    ))


def _cxs_request(method: str, url: str, payload: dict | None = None) -> dict | None:
    session = _cxs_session()
    _THREAD_LOCAL.last_status = None
    _THREAD_LOCAL.last_error = None
    _THREAD_LOCAL.last_retry_after = None
    last_reason = None
    for attempt in range(CXS_RETRIES):
        resp = None
        retry_after = None
        try:
            if method == "POST":
                resp = session.post(url, json=payload, timeout=CXS_TIMEOUT)
            else:
                resp = session.get(url, timeout=CXS_TIMEOUT)
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, dict) else None
            _THREAD_LOCAL.last_status = resp.status_code
            last_reason = f"HTTP {resp.status_code}"
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp)
                _THREAD_LOCAL.last_retry_after = retry_after
                if retry_after is not None and retry_after > CXS_RETRY_AFTER_CAP:
                    last_reason = f"HTTP 429 (Retry-After={retry_after:.0f}s)"
                    break
            elif resp.status_code == 404:
                try:
                    err_code = (resp.json() or {}).get("errorCode")
                except Exception:
                    err_code = None
                if err_code == "S21":
                    _THREAD_LOCAL.last_error = "http_404_s21"
                    last_reason = "HTTP 404 S21"
            if resp.status_code not in (429, 500, 502, 503, 504):
                break
        except Exception as exc:
            last_reason = type(exc).__name__
            if _is_dns_error(exc):
                _THREAD_LOCAL.last_error = "dns_error"
                last_reason = f"DNS {last_reason}"
                break
        if attempt < CXS_RETRIES - 1:
            is_429 = _THREAD_LOCAL.last_status == 429
            base = 2.0 if is_429 else 1.0
            cap = CXS_RETRY_AFTER_CAP if is_429 else 15.0
            delay = retry_after_delay(resp, attempt, base=base, cap=cap)
            if is_429 and retry_after is not None:
                delay = min(cap, max(delay, retry_after))
            time.sleep(delay)
    if last_reason:
        print(f"::warning::[Workday CXS] Request failed for {sanitize_log_url(url)} ({last_reason})")
    return None


def _discover_via_cxs(
    target: dict,
    seen_keys: set[tuple[str, str]],
    existing_urls: set[str],
    existing_keys: set[tuple[str, str]],
) -> tuple[str, list[dict]]:
    """Return (status, jobs) where status is 'ok', 'empty', 'partial', 'rate_limited', 'not_found', 'dns_error', or 'unavailable'."""
    parsed = _parse_workday_url(target["url"])
    if not parsed:
        return "unavailable", []
    origin, tenant, site = parsed
    list_url = f"{origin}/wday/cxs/{tenant}/{site}/jobs"
    discovered = []
    offset = 0
    total_seen = 0
    truncated = False
    for page_idx in range(MAX_PAGES):
        if page_idx > 0:
            time.sleep(CXS_PAGE_DELAY + random.uniform(0.05, 0.35))
        _THREAD_LOCAL.last_status = None
        _THREAD_LOCAL.last_error = None
        data = _cxs_request("POST", list_url, {"limit": CXS_LIMIT, "offset": offset, "searchText": SEARCH_KEYWORD})
        if data is None or not isinstance(data.get("jobPostings"), list):
            if offset == 0:
                if getattr(_THREAD_LOCAL, "last_status", None) == 429:
                    return "rate_limited", []
                last_err = getattr(_THREAD_LOCAL, "last_error", None)
                if last_err == "http_404_s21":
                    return "not_found", []
                if last_err == "dns_error":
                    return "dns_error", []
                return "unavailable", []
            truncated = True
            print(f"::warning::[Workday CXS] Truncated for {target['company']} at offset {offset}")
            break
        postings = data["jobPostings"]
        total = data.get("total")
        if not postings:
            break
        total_seen += len(postings)
        for item in postings:
            if not isinstance(item, dict):
                continue
            title = clean_text(item.get("title"))
            ext_path = (item.get("externalPath") or "").strip()
            if not title or not ext_path or not is_sustainability_title(title):
                continue
            job_url = safe_url(f"{origin}/{site}", f"/{site}{ext_path}")
            if not job_url:
                continue
            key = _canonical_workday_key(job_url)
            if job_url in existing_urls or (key and (key in seen_keys or key in existing_keys)):
                continue
            if key:
                seen_keys.add(key)
            discovered.append(
                {
                    "company": target["company"],
                    "company_sustain_id": target["company_sustain_id"],
                    "title": title,
                    "url": job_url,
                    "detail_url": f"{origin}/wday/cxs/{tenant}/{site}{ext_path}",
                    "location": clean_text(item.get("locationsText")) or None,
                    "posted_raw": item.get("postedOn") or "",
                }
            )
        offset += len(postings)
        if isinstance(total, int) and offset >= total:
            break
        if page_idx == MAX_PAGES - 1 and (not isinstance(total, int) or offset < total):
            truncated = True
            print(f"::warning::[Workday CXS] Reached MAX_PAGES ({MAX_PAGES}) for {target['company']} at offset {offset}/{total}")
    if truncated:
        return "partial", discovered
    return ("ok" if total_seen else "empty"), discovered


def _posted_date(*values):
    for raw in values:
        if not raw or "+" in str(raw):
            continue
        posted = parse_posted_date(raw, prefer_day_first=False)
        if posted:
            return posted
    return None


def _fetch_detail_cxs(job: dict) -> dict | None:
    data = _cxs_request("GET", job["detail_url"])
    if not data:
        raise RuntimeError(f"CXS detail unavailable for {job['url']}")
    info = data.get("jobPostingInfo")
    if not isinstance(info, dict):
        raise RuntimeError(f"Missing jobPostingInfo for {job['url']}")
    description = html_to_text(info.get("jobDescription"))
    if not description:
        return None
    raw_jt = clean_text(info.get("timeType"))
    primary = clean_text(info.get("location")) or job.get("location") or None
    locations = [primary, *(info.get("additionalLocations") or [])]
    local = dict.fromkeys(clean_text(place) for place in locations
                          if isinstance(place, str) and offline_india_check(place) is True)
    published_date = _posted_date(info.get("postedOn"), job.get("posted_raw"), info.get("startDate"))
    deadline = (info.get("endDate") or "")[:10] or None
    if not published_date or info.get("canApply") is False or info.get("posted") is False:
        return None
    if deadline and (not re.fullmatch(r"\d{4}-\d{2}-\d{2}", deadline)
                     or deadline < datetime.now(timezone.utc).date().isoformat()):
        return None
    return {
        "company_sustain_id": job["company_sustain_id"],
        "title": clean_text(info.get("title")) or job["title"],
        "job_url": job["url"],
        "location": "; ".join(local) or primary,
        "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
        "published_date": published_date,
        "application_deadline": deadline,
        "original_description": description,
        "is_active": True,
    }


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


def discover_jobs_for_company(
    page,
    target: dict,
    seen_keys: set[tuple[str, str]],
    existing_urls: set[str],
    existing_keys: set[tuple[str, str]],
    jobs: list[dict],
) -> str:
    base = target["url"]
    print(f"Scanning (PW): {target['company']}")
    try:
        response = page.goto(base, timeout=45000, wait_until="domcontentloaded")
        if response is None or response.status >= 400:
            status = response.status if response is not None else "no response"
            print(f"::warning::[Workday] Failed to load {target['company']}: HTTP {status}")
            return "failed"
    except Exception as exc:
        print(f"::warning::[Workday] Failed to load {target['company']}: {exc}")
        return "failed"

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
        reason, _ = inspect_page_issue(page, board=True)
        if reason in ACCESS_ISSUE_REASONS:
            print(f"::warning::[Workday] Board blocked ({reason}) for {target['company']}")
            return "failed"
        return "empty"

    seen_sigs = set()
    total_seen = 0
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
        total_seen += count

        for i in range(count):
            try:
                card = cards.nth(i)
                t = card.locator('[data-automation-id="jobTitle"]')
                title = safe_inner_text(t)
                if not title or not is_sustainability_title(title):
                    continue
                job_url = safe_url(page.url, safe_get_attribute(t, "href"))
                if not job_url:
                    continue
                key = _canonical_workday_key(job_url)
                if job_url in existing_urls or (key and (key in seen_keys or key in existing_keys)):
                    continue
                if key:
                    seen_keys.add(key)
                jobs.append(
                    {
                        "company": target["company"],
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
    return "ok" if total_seen else "empty"


async def _fetch_details(supabase, discovered: list[dict]) -> tuple[int, int, int]:
    sem = asyncio.Semaphore(CONCURRENCY)
    batch = SustainabilityBatch(supabase, BATCH_SIZE, ignore_duplicates=True)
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
                    posted = _posted_date(await safe_async('[data-automation-id="postedOn"] dd'))
                    if not posted:
                        return
                    await batch.add(
                        {
                            "company_sustain_id": job["company_sustain_id"],
                            "title": job["title"],
                            "job_url": job["url"],
                            "location": await safe_async('[data-automation-id="locations"] dd') or None,
                            "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
                            "published_date": posted,
                            "original_description": description,
                            "is_active": True,
                        }
                    )
                except Exception as exc:
                    detail_failed += 1
                    print(f"::warning::[Workday] Detail failed {job['url']}: {exc}")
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
            if r.get("jobs_page_url") and "workday" in (r.get("ats_detected") or "").lower()
        ]
    )
    if os.getenv("ESG_FOCUS") == "true":
        employers = {"morningstar", "spgi", "nasdaq", "issgovernance", "pwc", "jll",
                     "columbiasportswearcompany", "mgpru", "iff", "theapexgroup", "lseg"}
        targets = [t for t in targets if (urlparse(t["url"]).hostname or "").split(".")[0] in employers]
    if not targets:
        print("No Workday companies found.")
        return
    print(f"Found {len(targets)} Workday companies.")

    existing_urls = load_existing_urls(supabase, "jobs_sustain")
    existing_keys = {k for u in existing_urls if (k := _canonical_workday_key(u))}
    seen_keys: set[tuple[str, str]] = set()
    cxs_discovered: list[dict] = []
    pw_targets: list[dict] = []
    pw_discovered: list[dict] = []
    counts = Counter()
    observations = {}

    consecutive_429 = 0
    last_was_429 = False
    last_retry_after = None
    total_cooldown = 0.0
    for idx, target in enumerate(targets):
        if last_was_429 and total_cooldown >= CXS_MAX_TOTAL_COOLDOWN:
            remaining = len(targets) - idx
            print(
                f"::warning::[Workday] Exhausted {CXS_MAX_TOTAL_COOLDOWN:.0f}s 429 cooldown budget; "
                f"marking {remaining} remaining board(s) failed."
            )
            finished_at = datetime.now(timezone.utc).isoformat()
            for rem in targets[idx:]:
                counts["failed"] += 1
                counts["cxs"] += 1
                observations[rem["company_sustain_id"]] = {
                    "url": rem["url"],
                    "company": rem["company"],
                    "company_sustain_id": rem["company_sustain_id"],
                    "status": "failed",
                    "reason": "http_429_skipped",
                    "started_at": finished_at,
                    "finished_at": finished_at,
                }
            break
        if idx > 0:
            if last_was_429:
                base_cooldown = min(CXS_COOLDOWN_CAP, CXS_COOLDOWN_BASE * (2 ** (consecutive_429 - 1)))
                cooldown = min(CXS_COOLDOWN_CAP, max(base_cooldown, last_retry_after or 0.0))
                pause = min(CXS_COOLDOWN_CAP, cooldown + random.uniform(0.5, 2.0))
                total_cooldown += pause
                print(
                    f"[Workday] Cooling down {pause:.1f}s before {target['company']} "
                    f"(consecutive_429={consecutive_429})"
                )
                time.sleep(pause)
            else:
                time.sleep(CXS_BOARD_DELAY + random.uniform(0.15, 0.75))
        _THREAD_LOCAL.last_status = None
        _THREAD_LOCAL.last_retry_after = None
        started_at = datetime.now(timezone.utc).isoformat()
        status, jobs = _discover_via_cxs(target, seen_keys, existing_urls, existing_keys)
        hit_429 = status == "rate_limited" or (
            status == "partial" and getattr(_THREAD_LOCAL, "last_status", None) == 429
        )
        if hit_429:
            consecutive_429 += 1
            last_was_429 = True
            last_retry_after = getattr(_THREAD_LOCAL, "last_retry_after", None)
        else:
            last_was_429 = False
            last_retry_after = None
            if status in ("ok", "empty"):
                consecutive_429 = 0
        if status == "unavailable":
            pw_targets.append((target, started_at))
        elif status in ("rate_limited", "not_found", "dns_error"):
            reason = {"rate_limited": "http_429", "not_found": "http_404_s21", "dns_error": "dns_error"}[status]
            if status in ("not_found", "dns_error"):
                print(f"::warning::[Workday] Skipping Playwright fallback for {target['company']} ({reason})")
            finished_at = datetime.now(timezone.utc).isoformat()
            counts["failed"] += 1
            counts["cxs"] += 1
            observations[target["company_sustain_id"]] = {
                "url": target["url"],
                "company": target["company"],
                "company_sustain_id": target["company_sustain_id"],
                "status": "failed",
                "reason": reason,
                "started_at": started_at,
                "finished_at": finished_at,
            }
        else:
            finished_at = datetime.now(timezone.utc).isoformat()
            counts["failed" if status == "partial" else status] += 1
            counts["cxs"] += 1
            observations[target["company_sustain_id"]] = {
                "url": target["url"],
                "company": target["company"],
                "company_sustain_id": target["company_sustain_id"],
                "status": "success" if status == "ok" else ("empty" if status == "empty" else "failed"),
                "reason": "truncated" if status == "partial" else None,
                "started_at": started_at,
                "finished_at": finished_at,
            }
            cxs_discovered.extend(jobs)

    if pw_targets:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for target, started_at in pw_targets:
                    # Isolate each board in its own context so one failed navigation
                    # cannot interrupt subsequent companies.
                    context = browser.new_context(user_agent=USER_AGENT)
                    context.route("**/*", block_non_essential_resources)
                    page = context.new_page()
                    obs_reason = None
                    try:
                        status = discover_jobs_for_company(
                            page, target, seen_keys, existing_urls, existing_keys, pw_discovered
                        )
                        counts[status] += 1
                        if status != "failed":
                            counts["pw"] += 1
                        else:
                            obs_reason = "pw_failed"
                    except Exception as exc:
                        status = "failed"
                        obs_reason = type(exc).__name__
                        counts["failed"] += 1
                        print(f"::warning::[Workday] Aborting {target['company']}: {exc}")
                    finally:
                        context.close()
                    observations[target["company_sustain_id"]] = {
                        "url": target["url"],
                        "company": target["company"],
                        "company_sustain_id": target["company_sustain_id"],
                        "status": "success" if status == "ok" else status,
                        "reason": obs_reason,
                        "started_at": started_at,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
            finally:
                browser.close()

    print(
        f"Phase 1: discovered {len(cxs_discovered) + len(pw_discovered)} sustainability jobs "
        f"(cxs_boards={counts['cxs']}, pw_boards={counts['pw']}, fallback_attempted={len(pw_targets)})."
    )

    saved_total = 0
    failed_total = 0
    detail_failed_total = 0
    cxs_attempted = Counter(j["company_sustain_id"] for j in cxs_discovered)
    cxs_ok = Counter()
    cxs_failed = Counter()
    if cxs_discovered:
        records = []
        with ThreadPoolExecutor(max_workers=CXS_DETAIL_CONCURRENCY) as pool:
            fmap = {pool.submit(_fetch_detail_cxs, j): j for j in cxs_discovered}
            for fut in as_completed(fmap):
                job = fmap[fut]
                try:
                    rec = fut.result()
                    if rec:
                        records.append(rec)
                        cxs_ok[job["company_sustain_id"]] += 1
                except Exception as exc:
                    detail_failed_total += 1
                    cxs_failed[job["company_sustain_id"]] += 1
                    print(f"::warning::[Workday CXS] Detail failed {job['url']}: {exc}")
        if records:
            s, fl = upsert_jobs_batched(
                supabase, "jobs_sustain", records, batch_size=BATCH_SIZE, ignore_duplicates=True
            )
            saved_total += s
            failed_total += fl
        for cid, attempted in cxs_attempted.items():
            if attempted and cxs_ok[cid] == 0 and cxs_failed[cid] > 0 and cid in observations:
                observations[cid]["status"] = "failed"
                observations[cid]["reason"] = "details_failed"

    if pw_discovered:
        s, fl, df = asyncio.run(_fetch_details(supabase, pw_discovered))
        saved_total += s
        failed_total += fl
        detail_failed_total += df

    record_sustain_scrapes(supabase, list(observations.values()), label="Workday")
    print(
        f"Workday done (boards_ok={counts['ok']}, boards_empty={counts['empty']}, "
        f"boards_failed={counts['failed']}, detail_failed={detail_failed_total}, "
        f"saved={saved_total}, failed={failed_total})."
    )
    total_discovered = len(cxs_discovered) + len(pw_discovered)
    if failed_total:
        raise RuntimeError(f"{failed_total} Workday upserts failed")
    if total_discovered and not saved_total and detail_failed_total == total_discovered:
        raise RuntimeError(f"All {detail_failed_total} Workday detail fetches failed")
    if counts["failed"] == len(targets):
        raise RuntimeError(f"All {counts['failed']} Workday boards failed")
    if counts["failed"]:
        print(f"::warning::{counts['failed']} of {len(targets)} Workday boards failed")


if __name__ == "__main__":
    run()
