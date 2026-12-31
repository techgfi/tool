import asyncio
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
import logging
from pathlib import Path
import sys
from urllib.parse import urljoin, urlparse
import uuid

from dotenv import load_dotenv
from scrapling.fetchers import AsyncFetcher

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from level3.level3 import ATS_CONFIG, match_ats
from scraper_utils import create_supabase_from_env, fetch_all_rows, retry_call

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logging.getLogger("scrapling").setLevel(logging.WARNING)
logging.getLogger("curl_cffi").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

load_dotenv()

BASE_PATHS = (
    "/careers", "/jobs", "/join-us", "/join", "/opportunities",
    "/openings", "/vacancies", "/work-with-us",
    "/about/careers", "/company/careers", "/en/careers",
    "/career", "/job", "/opening", "/vacancy",
)

ATS_HINTS = {domain for cfg in ATS_CONFIG.values() for domain in cfg["domains"]} | {
    "naukri.com", "wellfound.com",
}

CONTENT_HINTS = (
    "openings", "positions", "roles", "departments", "location",
    "apply", "search jobs", "job listings", "join our team",
)

REQUEST_TIMEOUT_SECONDS = 20
MAX_CRAWL_PAGES = 15


def normalize_origin(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url if "://" in url else f"https://{url}")
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}".lower().rstrip("/")


def normalize_host(url: str) -> str:
    origin = normalize_origin(url)
    host = urlparse(origin).netloc.lower() if origin else ""
    return host.removeprefix("www.")


def abs_url(base: str, href: str) -> str:
    return urljoin(base.rstrip("/") + "/", href)


def google_favicon_v2(url: str, size: int = 64) -> str:
    norm_url = normalize_origin(url)
    if not norm_url:
        return ""
    return (
        "https://t1.gstatic.com/faviconV2"
        f"?client=SOCIAL&type=FAVICON&fallback_opts=TYPE,SIZE,URL&url={norm_url}&size={size}"
    )


def looks_like_job_url(href: str, text: str = "") -> bool:
    h = (href or "").lower()
    t = (text or "").lower()
    keybits = ("career", "job", "join-us", "joinus", "work-with-us", "opportunities", "openings", "vacancies")
    return any(k in h for k in keybits) or any(k in t for k in keybits)


def score_page_text(txt: str) -> int:
    low = (txt or "").lower()
    score = sum(1 for w in CONTENT_HINTS if w in low)
    if "jobposting" in low:
        score += 2
    return score


def contains_ats(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = parsed.netloc.lower()
    if not host:
        return False
    for ats in ATS_HINTS:
        if host == ats or host.endswith("." + ats):
            return True
    return False


async def fetch_static(url: str, timeout_s: int = REQUEST_TIMEOUT_SECONDS):
    try:
        # Scrapling AsyncFetcher timeout is in seconds, not milliseconds.
        return await AsyncFetcher.get(url, timeout=timeout_s, follow_redirects=True)
    except Exception as exc:
        logger.debug("Fetch failed for %s: %s", url, exc)
        return None


async def verify_homepage_url(domain: str) -> str:
    base = normalize_origin(domain)
    if not base:
        return ""
    page = await fetch_static(base)
    if not page:
        return base
    final_url = getattr(page, "url", None) or base
    return normalize_origin(final_url) or base


def extract_candidate_links(page, base_url: str):
    links = []
    for a in page.css("a"):
        href = a.attrib.get("href")
        if not href:
            continue
        links.append((abs_url(base_url, href), a.text or ""))
    return links


def evaluate_as_jobs_page(page, url: str):
    if contains_ats(url):
        return 0.95, "ats-url"

    # Short careers pages may render the entire board from an embed.
    for element in page.css("iframe[src], script[src]"):
        src = urljoin(url, element.attrib.get("src") or "")
        if contains_ats(src) and match_ats(src)[0]:
            return 0.95, "ats-embed"

    txt = page.get_all_text(ignore_tags=("script", "style")) or ""
    content_score = score_page_text(txt)
    links = extract_candidate_links(page, url)
    jobish_links = [u for (u, t) in links if looks_like_job_url(u, t)]
    ats_links = [u for (u, _) in links if contains_ats(u) and match_ats(u)[0]]

    confidence = 0.0
    reason = "low"
    if ats_links:
        confidence, reason = 0.9, "links-to-ats"
    elif len(jobish_links) >= 5:
        confidence, reason = 0.8, "many-jobish-links"
    elif content_score >= 3 and len(txt) > 500:
        confidence, reason = 0.75, "content-hints"
    elif looks_like_job_url(url) and content_score >= 1 and len(txt) >= 200:
        confidence, reason = 0.7, "url-and-content"
    return confidence, reason


async def try_direct_paths(base: str, include_root: bool = False):
    paths = (("",) + BASE_PATHS) if include_root else BASE_PATHS
    for path in paths:
        url = base + path
        page = await fetch_static(url)
        if not page or page.status != 200:
            continue
        conf, why = evaluate_as_jobs_page(page, getattr(page, "url", None) or url)
        if conf >= 0.7:
            return {"job_url": getattr(page, "url", None) or url, "confidence": conf, "method": f"direct:{why}"}
    return None


async def crawl_with_depth(base: str, max_depth: int = 2, max_pages: int = MAX_CRAWL_PAGES):
    base_host = normalize_host(base)
    visited = set()
    queued = {base}
    queue = deque([(base, 0)])
    incomplete = False

    while queue and len(visited) < max_pages:
        url, depth = queue.popleft()
        if url in visited or depth > max_depth:
            continue
        visited.add(url)

        page = await fetch_static(url)
        if page is None or page.status in (401, 403, 408, 429) or page.status >= 500:
            incomplete = True
            continue
        if page.status != 200:
            continue
        final_url = getattr(page, "url", None) or url
        conf, why = evaluate_as_jobs_page(page, final_url)
        if conf >= 0.7:
            return {"job_url": final_url, "confidence": conf, "method": f"depth-{depth}:{why}"}

        if depth < max_depth:
            for u, t in extract_candidate_links(page, final_url):
                if not looks_like_job_url(u, t):
                    continue
                host = normalize_host(u)
                if host != base_host and not host.endswith("." + base_host):
                    continue
                if u not in visited and u not in queued:
                    queued.add(u)
                    queue.append((u, depth + 1))
    # Only actual links and the homepage count. Speculative paths often fail.
    if incomplete:
        return {"job_url": "", "incomplete": True}
    return None


async def find_job_page_for_domain(verified_origin: str):
    if not verified_origin:
        return {"job_url": ""}

    hit = await try_direct_paths(verified_origin)
    if hit:
        return hit

    crawl = await crawl_with_depth(verified_origin, max_depth=2)
    if crawl and crawl["job_url"]:
        return crawl

    parsed = urlparse(verified_origin)
    bare_host = parsed.netloc.lower().removeprefix("www.")
    if bare_host and not bare_host.startswith("careers."):
        careers_sub = f"{parsed.scheme}://careers.{bare_host}"
        hit = await try_direct_paths(careers_sub, include_root=True)
        if hit:
            return hit

    return crawl or {"job_url": ""}


async def process_supabase_companies(concurrency: int = 20):
    supabase = create_supabase_from_env()
    rows = fetch_all_rows(
        lambda: supabase.table("input_list")
        .select("id,name,domain,description,status")
        .is_("status", "null")
        .order("id")
    )
    if not rows:
        logger.info("No pending companies found in input_list.")
        return

    existing = fetch_all_rows(
        lambda: supabase.table("companies").select("name,homepage_url").order("id")
    )
    existing_hosts = {normalize_host(r.get("homepage_url")) for r in existing if r.get("homepage_url")}
    existing_names = {(r.get("name") or "").strip().lower() for r in existing if r.get("name")}
    host_locks = defaultdict(asyncio.Lock)
    name_locks = defaultdict(asyncio.Lock)
    sem = asyncio.Semaphore(concurrency)
    stats = Counter()

    def update_status(list_id, status: str):
        retry_call(lambda: supabase.table("input_list").update({"status": status}).eq("id", list_id).execute())

    def insert_company(db_row: dict):
        retry_call(lambda: supabase.table("companies").insert(db_row).execute())

    async def worker(row):
        async with sem:
            list_id = row.get("id")
            company_name = (row.get("name") or "").strip()
            domain = (row.get("domain") or "").strip()
            list_description = (row.get("description") or "").strip()

            if not list_id:
                return
            if not company_name or not domain:
                await asyncio.to_thread(update_status, list_id, "Invalid Input")
                stats["invalid_input"] += 1
                return

            verified_origin = await verify_homepage_url(domain)
            if not verified_origin:
                await asyncio.to_thread(update_status, list_id, "Invalid Input")
                stats["invalid_input"] += 1
                return

            host_key = normalize_host(verified_origin)
            name_key = company_name.lower()
            # Wait for an in-flight duplicate. Only a committed company counts as existing.
            async with host_locks[host_key], name_locks[name_key]:
                if host_key in existing_hosts or name_key in existing_names:
                    await asyncio.to_thread(update_status, list_id, "Already Exist")
                    stats["already_exist"] += 1
                    return

                try:
                    res = await find_job_page_for_domain(verified_origin)
                except Exception as exc:
                    logger.warning("Discovery failed for %s (%s): %s", company_name, verified_origin, exc)
                    res = {"job_url": "", "incomplete": True}

                if res.get("incomplete"):
                    stats["incomplete"] += 1
                    return

                if not res.get("job_url"):
                    await asyncio.to_thread(update_status, list_id, "No Career Page")
                    stats["no_career_page"] += 1
                    return

                now_ts = datetime.now(timezone.utc).isoformat()
                db_row = {
                    "id": str(uuid.uuid4()),
                    "created_at": now_ts,
                    "updated_at": now_ts,
                    "name": company_name,
                    "homepage_url": verified_origin,
                    "careers_url": res["job_url"],
                    "logo_file_name": google_favicon_v2(verified_origin),
                    "description": list_description,
                    "list_id": list_id,
                }
                try:
                    await asyncio.to_thread(insert_company, db_row)
                except Exception as exc:
                    logger.error("Insert failed for %s: %s", company_name, exc)
                    stats["insert_failed"] += 1
                    return
                stats["inserted"] += 1
                existing_hosts.add(host_key)
                existing_names.add(name_key)
            try:
                await asyncio.to_thread(update_status, list_id, "Scanned")
            except Exception as exc:
                logger.error("Status update failed after insert for %s: %s", company_name, exc)
                stats["status_update_failed"] += 1

    await asyncio.gather(*(worker(row) for row in rows))
    logger.info("Pipeline complete: %s", dict(stats))
    if stats["insert_failed"] or stats["status_update_failed"]:
        raise RuntimeError(f"Company database writes failed: {dict(stats)}")
    if stats["incomplete"] and not (stats["inserted"] or stats["no_career_page"]):
        raise RuntimeError("All attempted career page scans were inconclusive")


if __name__ == "__main__":
    asyncio.run(process_supabase_companies(concurrency=20))
