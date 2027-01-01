import asyncio
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import sys
import time

from dotenv import load_dotenv
from playwright.async_api import async_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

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
    has_closed_heading,
    http_block_reason,
    inspect_page_issue,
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
MAX_LOAD_MORE = 50
MAX_TABLE_PAGES = 50
CONCURRENCY = 5


def _safe_inner(locator) -> str:
    try:
        return clean_text(locator.first.inner_text()) if locator.count() > 0 else ""
    except Exception:
        return ""


def _safe_attr(locator, attr: str) -> str | None:
    try:
        return locator.first.get_attribute(attr) if locator.count() > 0 else None
    except Exception:
        return None


async def _log_detail_skip(page, url: str, skips: Counter, default_reason: str):
    try:
        closed = await has_closed_heading(page)
    except Exception:
        closed = False
    if closed:
        try:
            title = clean_text(await page.title())[:120]
        except Exception:
            title = ""
        reason = "closed_heading"
    else:
        reason, title = await inspect_page_issue_async(page, board=False)
        if reason == "timeout":
            reason = default_reason
    skips[reason] += 1
    print(f"::warning::Detail skipped ({reason}, url={url}, final={page.url.split('?')[0]}, title={title!r})")


async def _fetch_details(supabase, discovered: list[dict]) -> tuple[int, int]:
    sem = asyncio.Semaphore(CONCURRENCY)
    batch = SustainabilityBatch(supabase, BATCH_SIZE, ignore_duplicates=True)
    skips = Counter()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)

        async def worker(job: dict):
            async with sem:
                # Keep tenant cookies and local storage separate across concurrent jobs.
                context = await browser.new_context(user_agent=USER_AGENT)
                await context.route("**/*", block_non_essential_resources_async)
                page = await context.new_page()
                try:
                    response = await page.goto(job["url"], timeout=35000, wait_until="domcontentloaded")
                    if response is None or response.status >= 400:
                        status = response.status if response is not None else "no_response"
                        skips[f"http_{status}"] += 1
                        print(f"::warning::Detail skipped (http_{status}, url={job['url']})")
                        return
                    try:
                        await page.wait_for_selector(
                            ".jd-container, .job-summary, .jd, .job-description", timeout=15000
                        )
                    except Exception:
                        try:
                            await page.wait_for_selector(".job-details, .section.mobile-section", timeout=5000)
                            await page.wait_for_timeout(1000)
                        except Exception:
                            await _log_detail_skip(page, job["url"], skips, "selector_timeout")
                            return

                    description = ""
                    for selector in (".jd-container", ".job-summary", ".jd", ".job-description"):
                        loc = page.locator(selector).first
                        if await loc.count() > 0:
                            text = clean_text(await loc.inner_text())
                            if len(text) > 50:
                                description = text
                                break
                    if not description:
                        await _log_detail_skip(page, job["url"], skips, "empty_or_short_description")
                        return

                    location = job["location"]
                    job_type = job["job_type"]
                    department = job["department"]
                    posted = job["posted"]
                    experience_text = ""

                    def apply_kv(label: str, val: str):
                        nonlocal location, job_type, department, posted, experience_text
                        if not val:
                            return
                        if "location" in label and not location:
                            location = val
                        elif ("employee type" in label or "employment type" in label or "job type" in label or label == "type") and not job_type:
                            job_type = val
                        elif ("department" in label or "function" in label) and not department:
                            department = val
                        elif "experience" in label and not experience_text:
                            experience_text = val
                        elif ("job posted on" in label or "posted date" in label or "date posted" in label) and not posted:
                            posted = parse_posted_date(val)

                    snapshot_items = page.locator(".section.mobile-section .grid-item")
                    for i in range(await snapshot_items.count()):
                        item = snapshot_items.nth(i)
                        lbl_loc = item.locator(".label").first
                        val_loc = item.locator(".value").first
                        if await lbl_loc.count() == 0 or await val_loc.count() == 0:
                            continue
                        apply_kv(clean_text(await lbl_loc.inner_text()).lower(), clean_text(await val_loc.inner_text()))

                    details = page.locator(".job-details .job-details-item")
                    for i in range(await details.count()):
                        item = details.nth(i)
                        lbl_loc = item.locator("label").first
                        val_loc = item.locator("p").first
                        if await lbl_loc.count() == 0 or await val_loc.count() == 0:
                            continue
                        apply_kv(clean_text(await lbl_loc.inner_text()).lower(), clean_text(await val_loc.inner_text()))

                    if not experience_text:
                        exp_item = page.locator(".job-details-item.experience-range p").first
                        if await exp_item.count() > 0:
                            experience_text = clean_text(await exp_item.inner_text())

                    min_exp, max_exp = parse_experience_range(experience_text)
                    await batch.add(
                        {
                            "company_sustain_id": job["company_sustain_id"],
                            "title": job["title"],
                            "original_description": description,
                            "job_type": normalize_job_type(job_type) or (job_type or None),
                            "department": department or None,
                            "job_url": job["url"],
                            "location": location or None,
                            "published_date": posted or datetime.now(timezone.utc).date().isoformat(),
                            "min_exp": min_exp,
                            "max_exp": max_exp,
                            "is_active": True,
                        }
                    )
                except Exception as exc:
                    skips["detail_error"] += 1
                    print(f"::warning::Detail failed {job['url']}: {exc}")
                finally:
                    await context.close()

        try:
            await asyncio.gather(*(worker(j) for j in discovered))
        finally:
            await browser.close()
    if skips:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(skips.items()))
        print(f"Detail skips: {summary}")
    return await batch.finish()


def _board_visits(targets, retry):
    # Finish the first pass before retrying blocked boards in fresh contexts.
    for target in targets:
        yield target, False
    if retry:
        print(f"[discovery] retrying {len(retry)} restricted boards in 60 seconds")
        time.sleep(60)
        for target in retry:
            yield target, True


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
            if r.get("jobs_page_url") and "darwinbox" in (r.get("ats_detected") or "").lower()
        ]
    )
    if not targets:
        print("No Darwinbox companies found.")
        return

    existing_urls = load_existing_urls(supabase, "jobs_sustain")
    seen_urls = set()
    discovered = []
    counts = Counter()
    observations = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            retry = []
            for target, retried in _board_visits(targets, retry):
                started_at = datetime.now(timezone.utc).isoformat()
                obs_status = None
                obs_reason = None
                context = browser.new_context(viewport={"width": 1920, "height": 1080}, user_agent=USER_AGENT)
                context.route("**/*", block_non_essential_resources)
                page = context.new_page()
                try:
                    for attempt in range(2):
                        try:
                            response = page.goto(target["url"], timeout=45000, wait_until="domcontentloaded")
                            if response is not None and http_block_reason(response.status):
                                break
                            if response is None or response.status >= 400:
                                status = response.status if response is not None else "no response"
                                raise RuntimeError(f"Navigation failed ({status})")
                            break
                        except Exception as nav_exc:
                            msg = str(nav_exc)
                            permanent = "Navigation failed (404)" in msg or "Navigation failed (410)" in msg
                            if attempt == 0 and not permanent:
                                print(f"[discovery] retrying {target['company']} ({target['url']}): {nav_exc}")
                                try:
                                    page.wait_for_timeout(1500)
                                except Exception:
                                    raise nav_exc
                                continue
                            raise
                    reason = None
                    restricted = http_block_reason(response.status if response is not None else None)
                    if not restricted:
                        try:
                            page.wait_for_function(
                                "() => !!document.querySelector('ui-job-tile, table.db-table-one tbody tr')",
                                timeout=20000,
                            )
                        except PlaywrightTimeoutError:
                            reason, title = inspect_page_issue(page, board=True)
                            restricted = reason if reason in ACCESS_ISSUE_REASONS else None
                    if restricted:
                        if not retried:
                            retry.append(target)
                            print(f"[discovery] {target['company']} queued for retry ({restricted})")
                        else:
                            counts["blocked"] += 1
                            obs_status = "failed"
                            obs_reason = restricted
                            print(f"::warning::[discovery] {target['company']} skipped after retry ({restricted})")
                        continue
                    if reason:
                        if reason == "empty":
                            counts["empty"] += 1
                            obs_status = "empty"
                            obs_reason = "empty"
                            print(f"[discovery] {target['company']} empty (final={page.url.split('?')[0]}, title={title!r})")
                        else:
                            counts["failed"] += 1
                            obs_status = "failed"
                            obs_reason = reason
                            print(
                                f"::warning::[discovery] {target['company']} failed "
                                f"({reason}, url={target['url']}, final={page.url.split('?')[0]}, title={title!r})"
                            )
                        continue

                    if page.locator("ui-job-tile").count() > 0:
                        for _ in range(MAX_LOAD_MORE):
                            load_more = page.locator('xpath=//span[normalize-space()="Load More Jobs"]').first
                            if load_more.count() == 0 or not load_more.is_visible():
                                break
                            before = page.locator("ui-job-tile").count()
                            try:
                                load_more.scroll_into_view_if_needed()
                                load_more.click(timeout=5000)
                                page.wait_for_timeout(1500)
                            except Exception:
                                break
                            if page.locator("ui-job-tile").count() <= before:
                                break
                        cards = page.locator("ui-job-tile")
                        for i in range(cards.count()):
                            card = cards.nth(i)
                            title = _safe_inner(card.locator(".job-title"))
                            if not title or not is_sustainability_title(title):
                                continue
                            job_url = safe_url(page.url, _safe_attr(card.locator("a.action-btn"), "href"))
                            if not job_url or job_url in seen_urls or job_url in existing_urls:
                                continue
                            seen_urls.add(job_url)
                            discovered.append(
                                {
                                    "company_sustain_id": target["company_sustain_id"],
                                    "title": title,
                                    "url": job_url,
                                    "department": _safe_inner(card.locator('img[src*="department"] >> xpath=following-sibling::span')),
                                    "location": "",
                                    "job_type": "",
                                    "posted": None,
                                }
                            )
                    elif page.locator("table.db-table-one").count() > 0:
                        seen_sigs = set()
                        for _ in range(MAX_TABLE_PAGES):
                            trows = page.locator("table.db-table-one tbody tr")
                            count = trows.count()
                            if count == 0:
                                break
                            sig = _safe_inner(trows.first)
                            if sig in seen_sigs:
                                break
                            seen_sigs.add(sig)
                            for i in range(count):
                                row = trows.nth(i)
                                title_el = row.locator('td[data-th="Job title"] a')
                                title = _safe_inner(title_el)
                                if not title or not is_sustainability_title(title):
                                    continue
                                job_url = safe_url(page.url, _safe_attr(title_el, "href"))
                                if not job_url or job_url in seen_urls or job_url in existing_urls:
                                    continue
                                seen_urls.add(job_url)
                                discovered.append(
                                    {
                                        "company_sustain_id": target["company_sustain_id"],
                                        "title": title,
                                        "url": job_url,
                                        "department": _safe_inner(row.locator('td[data-th="Home Team"] span')),
                                        "location": _safe_inner(row.locator('td[data-th="Location"] span')),
                                        "job_type": _safe_inner(row.locator('td[data-th="Employee Type"] span')),
                                        "posted": parse_posted_date(_safe_inner(row.locator('td[data-th="Job posted on"] span'))),
                                    }
                                )
                            next_btn = page.locator("li.pagination-next:not(.disabled) a").first
                            if next_btn.count() == 0 or not next_btn.is_visible():
                                break
                            try:
                                next_btn.click(timeout=5000)
                                page.wait_for_timeout(2000)
                            except Exception:
                                break
                    counts["success"] += 1
                    obs_status = "success"
                except Exception as exc:
                    counts["failed"] += 1
                    counts["errors"] += 1
                    obs_status = "failed"
                    obs_reason = type(exc).__name__
                    print(f"::warning::[discovery] {target['company']} error ({target['url']}): {exc}")
                finally:
                    if obs_status is not None:
                        observations[target["company_sustain_id"]] = {
                            "url": target["url"],
                            "company": target["company"],
                            "company_sustain_id": target["company_sustain_id"],
                            "status": obs_status,
                            "reason": obs_reason,
                            "started_at": started_at,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                        }
                    context.close()
        finally:
            browser.close()

    print(
        f"Phase 1: discovered {len(discovered)} new sustainability jobs "
        f"(success={counts['success']}, empty={counts['empty']}, blocked={counts['blocked']}, failed={counts['failed']})."
    )
    if counts["blocked"] == len(targets):
        print("::warning::All Darwinbox boards blocked access. No listings could be checked.")
    saved, failed = asyncio.run(_fetch_details(supabase, discovered)) if discovered else (0, 0)
    record_sustain_scrapes(supabase, list(observations.values()), label="Darwinbox")
    print(f"Darwinbox done (saved={saved}, failed={failed}).")
    if failed:
        raise RuntimeError(f"{failed} Darwinbox upserts failed")
    if counts["errors"] or (counts["failed"] and not (counts["success"] or counts["empty"])):
        raise RuntimeError(f"Job board visits failed: {counts['failed']}")
    if counts["blocked"] + counts["failed"] == len(targets):
        raise RuntimeError(
            f"All {len(targets)} Darwinbox boards failed or blocked access "
            f"(blocked={counts['blocked']}, failed={counts['failed']})"
        )


if __name__ == "__main__":
    run()
