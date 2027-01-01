from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
import threading
import time
from urllib.parse import urlparse

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright
import requests

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scraper_utils import (
    ACCESS_ISSUE_REASONS,
    USER_AGENT,
    block_non_essential_resources,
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
    retry_after_delay,
    safe_url,
    smart_browser_location,
    smart_location,
    upsert_jobs_batched,
)

load_dotenv()

BATCH_SIZE = 20
API_LIMIT = 100
MAX_API_PAGES = 80
MAX_LOAD_MORE = 50
_POSTING_ID_RE = re.compile(r"smartrecruiters\.com/[^/?#]+/(\d+)", re.IGNORECASE)
_THREAD_LOCAL = threading.local()


def _label(obj) -> str:
    return clean_text(obj.get("label")) if isinstance(obj, dict) else ""


def _extract_slug(url: str) -> str | None:
    parsed = urlparse((url or "").strip())
    if "smartrecruiters.com" not in parsed.netloc.lower():
        return None
    parts = [p for p in parsed.path.split("/") if p]
    return parts[0] if parts else None


def _extract_posting_id(url: str) -> str | None:
    m = _POSTING_ID_RE.search(url or "")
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
        resp = None
        status_code = None
        try:
            resp = session.get(url, timeout=20)
            status_code = resp.status_code
            if status_code == 200:
                data = resp.json()
                return data if isinstance(data, dict) else None
            last_reason = f"HTTP {status_code}"
            if status_code not in (429, 500, 502, 503, 504):
                break
        except Exception as exc:
            last_reason = type(exc).__name__
        if attempt < retries - 1:
            base = 2.0 if status_code == 429 else 1.0
            time.sleep(retry_after_delay(resp, attempt, base=base, cap=30.0))
    if last_reason:
        print(f"::warning::[SmartRecruiters] API request failed for {url.split('?', 1)[0]} ({last_reason})")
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


def _foreign_location(loc):
    country = str(loc.get("country") or "").strip().lower() if isinstance(loc, dict) else ""
    return bool(country and country not in {"in", "ind", "india"})


class ForeignPosting(Exception):
    """Skip this posting even when the browser fallback has no country."""


def _discover_api(
    target: dict,
    existing_urls: set[str],
    existing_ids: set[str],
    seen_ids: set[str],
    stats: dict | None = None,
) -> list[dict] | None:
    slug = _extract_slug(target["url"])
    if not slug:
        return None
    discovered = []
    page_seen_ids = set()
    offset = 0
    truncated = False
    for page_idx in range(MAX_API_PAGES):
        payload = _get_json(
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit={API_LIMIT}&offset={offset}"
        )
        if payload is None or not isinstance(payload.get("content"), list):
            if offset == 0:
                return None
            truncated = True
            print(f"::warning::SmartRecruiters API truncated for {slug} at offset {offset}")
            break
        content = payload["content"]
        if not content:
            break

        added = 0
        for item in content:
            posting_id = str(item.get("id") or "").strip()
            title = clean_text(item.get("name"))
            if not posting_id or not title or posting_id in page_seen_ids:
                continue
            page_seen_ids.add(posting_id)
            added += 1
            if _foreign_location(item.get("location")) or not is_sustainability_title(title):
                continue
            if posting_id in existing_ids or posting_id in seen_ids:
                continue
            seen_ids.add(posting_id)
            raw_jt = _label(item.get("typeOfEmployment"))
            discovered.append(
                {
                    "company_sustain_id": target["company_sustain_id"],
                    "title": title,
                    "job_url": f"https://jobs.smartrecruiters.com/{slug}/{posting_id}",
                    "slug": slug,
                    "posting_id": posting_id,
                    "location": smart_location(item.get("location")),
                    "job_type": normalize_job_type(raw_jt) or (raw_jt or None),
                    "department": _label(item.get("department")) or None,
                    "industry": _label(item.get("industry")) or None,
                    "published_date": parse_posted_date(item.get("releasedDate")),
                }
            )
        if added == 0:
            break
        offset += len(content)
        total = payload.get("totalFound")
        if isinstance(total, int) and offset >= total:
            break
        if page_idx == MAX_API_PAGES - 1 and (not isinstance(total, int) or offset < total):
            truncated = True
            print(f"::warning::[SmartRecruiters] API reached MAX_API_PAGES ({MAX_API_PAGES}) for {slug} at offset {offset}")
    if stats is not None:
        stats["truncated"] = truncated
    return discovered


def _fetch_detail_api(job: dict) -> dict | None:
    data = _get_json(f"https://api.smartrecruiters.com/v1/companies/{job['slug']}/postings/{job['posting_id']}")
    if not data:
        print(f"::warning::SmartRecruiters detail API failed for {job['job_url']}")
        return None
    if _foreign_location(data.get("location")):
        raise ForeignPosting
    description = _format_job_ad(data.get("jobAd"))
    if not description:
        print(f"::warning::SmartRecruiters detail API missing description for {job['job_url']}")
        return None
    canonical_url = safe_url("", data.get("postingUrl")) or job["job_url"]
    raw_jt = _label(data.get("typeOfEmployment"))
    return {
        "company_sustain_id": job["company_sustain_id"],
        "title": job["title"],
        "job_url": canonical_url,
        "location": smart_location(data.get("location"), job["location"]),
        "job_type": normalize_job_type(raw_jt) or (raw_jt or job["job_type"]),
        "department": _label(data.get("department")) or job["department"],
        "industry": _label(data.get("industry")) or job.get("industry"),
        "published_date": parse_posted_date(data.get("releasedDate")) or job["published_date"] or datetime.now(timezone.utc).date().isoformat(),
        "original_description": description,
        "is_active": True,
    }


def _scrape_pw_fallback(
    supabase, targets: list[dict], existing_urls: set[str], existing_ids: set[str],
    seen_ids: set[str], pending_details: list[dict],
    board_statuses: dict | None = None,
    detail_ok: dict | None = None,
) -> tuple[int, int, int]:
    saved_total = 0
    failed_total = 0
    pw_failed = 0
    discovered = list(pending_details)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT)
        context.route("**/*", block_non_essential_resources)
        page = context.new_page()
        try:
            for target in targets:
                started_at = datetime.now(timezone.utc).isoformat()
                status = "empty"
                try:
                    response = page.goto(target["url"], timeout=45000, wait_until="domcontentloaded")
                    if response is None or response.status >= 400:
                        http_status = response.status if response is not None else "no response"
                        pw_failed += 1
                        status = "failed"
                        print(f"::warning::[SmartRecruiters] Failed to load {target['company']}: HTTP {http_status}")
                        continue
                    try:
                        page.wait_for_selector("div.openings-body", timeout=15000)
                    except Exception:
                        reason, _ = inspect_page_issue(page, board=True)
                        if reason in ACCESS_ISSUE_REASONS:
                            pw_failed += 1
                            status = "failed"
                            print(f"::warning::[SmartRecruiters] Board blocked ({reason}) for {target['company']}")
                        continue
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
                    items = page.locator("li.opening-job")
                    if items.count() > 0:
                        status = "success"
                    for i in range(items.count()):
                        job = items.nth(i)
                        title_el = job.locator("h4.job-title").first
                        link_el = job.locator("a.details").first
                        if title_el.count() == 0 or link_el.count() == 0:
                            continue
                        title = clean_text(title_el.inner_text())
                        if not title or not is_sustainability_title(title):
                            continue
                        job_url = safe_url(page.url, link_el.get_attribute("href"))
                        if not job_url or job_url in existing_urls:
                            continue
                        pid = _extract_posting_id(job_url)
                        if pid and (pid in existing_ids or pid in seen_ids):
                            continue
                        if pid:
                            seen_ids.add(pid)
                        discovered.append({"company_sustain_id": target["company_sustain_id"], "title": title, "job_url": job_url})
                except Exception as exc:
                    pw_failed += 1
                    status = "failed"
                    print(f"::warning::[SmartRecruiters] Playwright fallback error on {target['company']}: {exc}")
                finally:
                    if board_statuses is not None:
                        board_statuses[target["company_sustain_id"]] = {
                            "url": target["url"],
                            "company": target["company"],
                            "company_sustain_id": target["company_sustain_id"],
                            "status": status,
                            "reason": "pw_failed" if status == "failed" else None,
                            "started_at": started_at,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                        }

            batch = []
            for job in discovered:
                try:
                    response = page.goto(job["job_url"], timeout=45000, wait_until="domcontentloaded")
                    if response is None or response.status >= 400:
                        raise RuntimeError("Detail page unavailable")
                    posting = extract_jsonld_jobposting(page.content())
                    description = html_to_text(posting.get("description")) if posting else ""
                    if not description:
                        parts = []
                        for sec_id, heading in (
                            ("#st-companyDescription .wysiwyg", "Company Description"),
                            ("#st-jobDescription .wysiwyg", "Job Description"),
                            ("#st-qualifications .wysiwyg", "Qualifications"),
                            ("#st-additionalInformation .wysiwyg", "Additional Info"),
                        ):
                            el = page.locator(sec_id).first
                            if el.count() > 0:
                                txt = clean_text(el.inner_text())
                                if txt:
                                    parts.append(f"{heading}\n{txt}")
                        description = "\n\n".join(parts)
                    if not description:
                        el = page.locator('[itemprop="description"]').first
                        if el.count() > 0:
                            description = clean_text(el.inner_text())
                    if not description:
                        raise ValueError("No description on detail page")

                    loc_el = page.locator(".c-spl-job-location__place").first
                    location = clean_text(loc_el.inner_text()) if loc_el.count() > 0 else ""
                    if not location:
                        meta_loc = page.locator('li[itemprop="jobLocation"]').first
                        if meta_loc.count() > 0:
                            location = clean_text(meta_loc.inner_text().replace("Location", ""))
                    type_el = page.locator('[itemprop="employmentType"]').first
                    raw_jt = clean_text(type_el.inner_text()) if type_el.count() > 0 else ""
                    date_meta = page.locator('meta[itemprop="datePosted"]').first
                    ind_meta = page.locator('meta[itemprop="industry"]').first
                    industry = clean_text(ind_meta.get_attribute("content")) if ind_meta.count() > 0 else ""
                    published = parse_posted_date(posting.get("datePosted")) if posting else None
                    if not published and date_meta.count() > 0:
                        published = parse_posted_date(date_meta.get_attribute("content"))
                    batch.append(
                        {
                            "company_sustain_id": job["company_sustain_id"],
                            "title": job["title"],
                            "job_url": job["job_url"],
                            "location": smart_browser_location(job.get("location"), location),
                            "job_type": normalize_job_type(raw_jt) or raw_jt or job.get("job_type"),
                            "department": job.get("department"),
                            "industry": industry or job.get("industry"),
                            "published_date": published or job.get("published_date") or datetime.now(timezone.utc).date().isoformat(),
                            "original_description": description,
                            "is_active": True,
                        }
                    )
                    if detail_ok is not None:
                        cid = job["company_sustain_id"]
                        detail_ok[cid] = detail_ok.get(cid, 0) + 1
                except Exception as exc:
                    print(f"::warning::SmartRecruiters detail failed for {job['job_url']} ({type(exc).__name__})")
                    continue
                if len(batch) >= BATCH_SIZE:
                    s, f = upsert_jobs_batched(supabase, "jobs_sustain", batch, batch_size=BATCH_SIZE)
                    saved_total += s
                    failed_total += f
                    batch.clear()
            if batch:
                s, f = upsert_jobs_batched(supabase, "jobs_sustain", batch, batch_size=BATCH_SIZE)
                saved_total += s
                failed_total += f
        finally:
            browser.close()
    return saved_total, failed_total, pw_failed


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
            if r.get("jobs_page_url") and "smartrecruiters" in (r.get("ats_detected") or "").lower()
        ]
    )
    if not targets:
        print("No SmartRecruiters companies found.")
        return

    existing_urls = load_existing_urls(supabase, "jobs_sustain")
    existing_ids = {pid for u in existing_urls if (pid := _extract_posting_id(u))}
    seen_ids = set()
    api_discovered = []
    pw_targets = []
    pending_details = []
    observations = {}
    for target in targets:
        started_at = datetime.now(timezone.utc).isoformat()
        api_stats = {}
        found = _discover_api(target, existing_urls, existing_ids, seen_ids, stats=api_stats)
        if found is None:
            pw_targets.append(target)
        else:
            status = "failed" if api_stats.get("truncated") else ("success" if found else "empty")
            observations[target["company_sustain_id"]] = {
                "url": target["url"],
                "company": target["company"],
                "company_sustain_id": target["company_sustain_id"],
                "status": status,
                "reason": "truncated" if api_stats.get("truncated") else None,
                "started_at": started_at,
                "finished_at": datetime.now(timezone.utc).isoformat(),
            }
            api_discovered.extend(found)

    saved_total = 0
    failed_total = 0
    api_attempted = {j["company_sustain_id"]: 0 for j in api_discovered}
    api_ok = {j["company_sustain_id"]: 0 for j in api_discovered}
    for j in api_discovered:
        api_attempted[j["company_sustain_id"]] += 1
    if api_discovered:
        batch = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            future_map = {pool.submit(_fetch_detail_api, j): j for j in api_discovered}
            for f in as_completed(future_map):
                job = future_map[f]
                try:
                    rec = f.result()
                except ForeignPosting:
                    api_attempted[job["company_sustain_id"]] -= 1
                    continue
                except Exception as exc:
                    print(f"::warning::SmartRecruiters detail worker failed for {job['job_url']}: {exc}")
                    rec = None
                if not rec:
                    if job["job_url"] not in existing_urls:
                        pending_details.append(job)
                    continue
                if rec["job_url"] in existing_urls:
                    api_attempted[job["company_sustain_id"]] -= 1
                    continue
                api_ok[job["company_sustain_id"]] += 1
                batch.append(rec)
                if len(batch) >= BATCH_SIZE:
                    s, fl = upsert_jobs_batched(supabase, "jobs_sustain", batch, batch_size=BATCH_SIZE)
                    saved_total += s
                    failed_total += fl
                    batch.clear()
        if batch:
            s, fl = upsert_jobs_batched(supabase, "jobs_sustain", batch, batch_size=BATCH_SIZE)
            saved_total += s
            failed_total += fl
    pw_boards_failed = 0
    pw_ok = {}
    if pw_targets or pending_details:
        s, fl, pw_boards_failed = _scrape_pw_fallback(
            supabase, pw_targets, existing_urls, existing_ids, seen_ids, pending_details,
            board_statuses=observations,
            detail_ok=pw_ok,
        )
        saved_total += s
        failed_total += fl
    for cid, attempted in api_attempted.items():
        if attempted and api_ok[cid] == 0 and pw_ok.get(cid, 0) == 0 and cid in observations:
            observations[cid]["status"] = "failed"
            observations[cid]["reason"] = "details_failed"

    record_sustain_scrapes(supabase, list(observations.values()), label="SmartRecruiters")
    boards_failed = sum(1 for obs in observations.values() if obs["status"] == "failed")
    print(
        f"SmartRecruiters done (targets={len(targets)}, pw_fallback={len(pw_targets)}, "
        f"pw_boards_failed={pw_boards_failed}, boards_failed={boards_failed}, saved={saved_total}, failed={failed_total})."
    )
    if pw_boards_failed == len(targets):
        raise RuntimeError(f"All {pw_boards_failed} SmartRecruiters boards failed")
    if observations and boards_failed == len(observations) and saved_total == 0:
        raise RuntimeError(f"All {boards_failed} SmartRecruiters boards failed")
    if pending_details and not saved_total and not failed_total:
        raise RuntimeError("No SmartRecruiters descriptions recovered after API failures")
    if failed_total:
        raise RuntimeError(f"{failed_total} SmartRecruiters upserts failed")


if __name__ == "__main__":
    run()
