from __future__ import annotations

import asyncio
from collections import Counter
from html import unescape
import logging
import os
from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING, Dict, Optional, Tuple
from urllib.parse import urlparse

from dotenv import load_dotenv

if TYPE_CHECKING:
    from playwright.async_api import Page

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scraper_utils import (
    PageGone,
    navigate_pending,
    block_non_essential_resources_async,
    create_supabase_from_env,
    fetch_all_rows,
    retry_call,
)

MAX_PAGES = int(os.getenv("MAX_PAGES", "10"))
NAV_TIMEOUT = int(os.getenv("NAV_TIMEOUT", "15000"))
SETTLE_MS = int(os.getenv("SETTLE_MS", "1500"))

STATUS_SCANNED = "scanned"
STATUS_NOT_FOUND = "not ats found"

RESERVED_SLUGS = {
    "www", "blog", "resources", "about", "pricing", "docs", "help", "support",
    "developers", "developer", "api", "app", "embed", "oauth", "login", "signup",
    "static", "cdn", "assets", "status", "careers", "career", "jobs", "job",
    "legal", "privacy", "terms", "security", "customers", "partners", "press",
    "contact", "apply", "recruiting", "search", "candidate", "en", "en-us",
    "open-roles", "iam", "jobdetail", "jobdetail.ftl", "jobsearch.ftl",
}

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger(__name__)

ATS_CONFIG: Dict[str, Dict[str, object]] = {
    "iCIMS": {
        "domains": ("icims.com",),
        "regex": r"https?://([^./?#]+)\.icims\.com",
        "template": "https://{0}.icims.com/jobs/",
    },
    "SuccessFactors": {
        "domains": ("successfactors.com", "successfactors.eu", "sapsf.com"),
        "regex": r"https?://((?:career\d*\.)?(?:successfactors\.(?:com|eu)|sapsf\.com))/career\?(?:.*&)?company=([^&#]+)",
        "template": "https://{0}/career?company={1}",
        "slug_group": 2,
    },
    "Taleo": {
        "domains": ("taleo.net",),
        "regex": r"https?://([^./?#]+)\.taleo\.net(?:/careersection/([^/?#]+)(?=/jobsearch\.ftl|/|$))?",
    },
    "Recruiterbox": {
        "domains": ("recruiterbox.com",),
        "regex": r"recruiterbox\.com/([^/?#]+)",
        "template": "https://{0}.recruiterbox.com/jobs",
    },
    "JazzHR": {
        "domains": ("applytojob.com",),
        "regex": r"https?://([^./?#]+)\.applytojob\.com",
        "template": "https://{0}.applytojob.com/apply",
    },
    "Breezy HR": {
        "domains": ("breezy.hr",),
        "regex": r"https?://([^./?#]+)\.breezy\.hr",
        "template": "https://{0}.breezy.hr/",
    },
    "FactoHR": {
        "domains": ("factohr.com",),
        "regex": r"factohr\.com/([^/?#]+)",
        "template": "https://{0}.factohr.com/careers",
    },
    "Ashby": {
        "domains": ("ashbyhq.com",),
        "regex": r"jobs\.ashbyhq\.com/([^/?#]+)",
        "template": "https://jobs.ashbyhq.com/{0}",
    },
    "RecruitCRM": {
        "domains": ("recruitcrm.io",),
        "regex": r"recruitcrm\.io/(apply/[^/?#]+|[^/?#]+)",
        "template": "https://recruitcrm.io/{0}",
    },
    "Rippling": {
        "domains": ("rippling.com",),
        "regex": r"(?:ats\.rippling\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)|www\.rippling\.com/careers/([^/?#]+))",
        "template": "https://ats.rippling.com/{0}/jobs",
    },
    "PyjamaHR": {
        "domains": ("pyjamahr.com",),
        "regex": r"pyjamahr\.com/careers\?(?:.*&)?company=([^&#]+)",
        "template": "https://app.pyjamahr.com/careers?company={0}",
    },
    "ZipRecruiter": {
        "domains": ("ziprecruiter.com",),
        "regex": r"ziprecruiter\.com/(?:candidate/search\?(?:.*&)?company=([^&#]+)|c/([^/?#]+)/Jobs)",
        "template": "https://www.ziprecruiter.com/candidate/search?company={0}",
    },
    "Lever": {
        "domains": ("lever.co",),
        "regex": r"jobs\.(?:(eu)\.)?lever\.co/([^/?#]+)",
    },
    "Zoho Recruit": {
        "domains": ("zohorecruit.com", "zohorecruit.in", "zohorecruit.eu"),
        "regex": r"https?://([^./?#]+)\.zohorecruit\.(com|in|eu)",
        "template": "https://{0}.zohorecruit.{1}/jobs/careers",
    },
    "Keka": {
        "domains": ("keka.com",),
        "regex": r"https?://([^./?#]+)\.keka\.com",
        "template": "https://{0}.keka.com/careers/",
    },
    "Workable": {
        "domains": ("workable.com",),
        "regex": r"(?:apply|jobs)\.workable\.com/([^/?#]+)",
        "template": "https://apply.workable.com/{0}/",
    },
    "Workday": {
        "domains": ("myworkdayjobs.com", "myworkdaysite.com"),
        "regex": (
            r"https?://("
            r"[^./?#]+\.(?:wd\d+\.)?myworkdayjobs\.com(?:/(?:[a-z]{2}(?:-[A-Z]{2})?/)?(?!job\b|wday\b|assets\b|static\b)[^/?#]+)?"
            r"|wd\d+\.myworkdaysite\.com/(?:[a-z]{2}(?:-[A-Z]{2})?/)?recruiting/([^/?#]+)(?:/(?!job\b|wday\b|assets\b|static\b)[^/?#]+)?"
            r")"
        ),
    },
    "Darwinbox": {
        "domains": ("darwinbox.in", "darwinbox.com"),
        "regex": r"https?://([^./?#]+)\.darwinbox\.(in|com)",
        "template": "https://{0}.darwinbox.{1}/ms/candidatev2/main/careers/allJobs",
    },
    "Greenhouse": {
        "domains": ("greenhouse.io",),
        "regex": r"(?:(?:boards|job-boards)\.(?:(eu)\.)?greenhouse\.io/(?:embed/job_board(?:/js)?\?(?:.*&)?for=([^&#]+)|([^/?#]+)))",
    },
    "Teamtailor": {
        "domains": ("teamtailor.com",),
        "regex": r"https?://([^./?#]+)\.teamtailor\.com",
        "template": "https://{0}.teamtailor.com/jobs",
    },
    "Jobvite": {
        "domains": ("jobvite.com",),
        "regex": r"jobs\.jobvite\.com/([^/?#]+)",
        "template": "https://jobs.jobvite.com/{0}/jobs",
    },
    "SmartRecruiters": {
        "domains": ("smartrecruiters.com",),
        "regex": r"(?:careers|jobs|www)\.smartrecruiters\.com/([^/?#]+)",
        "template": "https://careers.smartrecruiters.com/{0}",
    },
    "BambooHR": {
        "domains": ("bamboohr.com",),
        "regex": r"https?://([^./?#]+)\.bamboohr\.com",
        "template": "https://{0}.bamboohr.com/careers",
    },
    "Eightfold": {
        "domains": ("eightfold.ai",),
        "regex": r"https?://([^./?#]+)\.eightfold\.ai/careers",
        "template": "https://{0}.eightfold.ai/careers",
    },
    "Oracle Cloud": {
        "domains": ("oraclecloud.com",),
        "regex": r"https?://([^/?#]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[^/?#]+/sites/([^/?#]+)",
        "template": "https://{0}/hcmUI/CandidateExperience/en/sites/{1}/jobs",
        "slug_group": 2,
    },
}


def is_valid_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    parsed = urlparse(value.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def extract_urls_from_html(html: str) -> list[str]:
    text = unescape(html)
    urls = []
    for raw in re.findall(r'(?:https?:)?//[^\s"\'<>]+', text):
        cleaned = raw.rstrip("\\),;")
        urls.append(f"https:{cleaned}" if cleaned.startswith("//") else cleaned)
    return urls


def _first_group(match: re.Match) -> Optional[str]:
    for group in match.groups():
        if group:
            return group
    return None


def reconstruct_url(text: str, ats: str) -> Optional[str]:
    cfg = ATS_CONFIG[ats]
    match = re.search(str(cfg["regex"]), text, re.IGNORECASE)
    if not match:
        return None

    if ats == "Workday":
        full_path = match.group(1).rstrip("/")
        after = text[match.end() :]
        parts = full_path.split("/")
        host = parts[0].lower()
        sub = host.split(".", 1)[0]
        if sub in RESERVED_SLUGS and "myworkdaysite.com" not in host:
            return None
        if match.group(2) and match.group(2).lower() in RESERVED_SLUGS:
            return None
        missing_site_slug = len(parts) == 1 or (
            bool(match.group(2))
            and (
                (len(parts) == 3 and parts[1].lower() == "recruiting")
                or (len(parts) == 4 and parts[2].lower() == "recruiting")
            )
        )
        if missing_site_slug and re.match(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:wday|assets|static|job)(?:/|$)", after, re.IGNORECASE):
            return None
        if len(parts) > 1:
            last_seg = parts[-1].lower()
            if last_seg in {"wday", "assets", "static", "cdn", "job"} or re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", last_seg):
                return None
        return f"https://{full_path}"

    if ats == "Lever":
        region, slug = match.group(1), match.group(2)
        if not slug or slug.lower() in RESERVED_SLUGS:
            return None
        host = "jobs.eu.lever.co" if region else "jobs.lever.co"
        return f"https://{host}/{slug}"

    if ats == "Greenhouse":
        region = match.group(1)
        slug = match.group(2) or match.group(3)
        if not slug or slug.lower() in RESERVED_SLUGS:
            return None
        host = "boards.eu.greenhouse.io" if region else "boards.greenhouse.io"
        return f"https://{host}/{slug}"

    if ats == "Taleo":
        tenant = match.group(1)
        if tenant.lower() in RESERVED_SLUGS:
            return None
        section = match.group(2)
        if not section or section.lower() in RESERVED_SLUGS or "." in section:
            section = "2"
        return f"https://{tenant}.taleo.net/careersection/{section}/jobsearch.ftl"

    if ats == "RecruitCRM":
        slug = match.group(1)
        if slug.lower() in RESERVED_SLUGS or slug.lower() == "apply/":
            return None
        return f"https://recruitcrm.io/{slug}"

    if ats in ("Zoho Recruit", "SuccessFactors", "Oracle Cloud", "Darwinbox"):
        slug_group = int(cfg.get("slug_group", 1))
        if match.group(slug_group).lower() in RESERVED_SLUGS:
            return None
        return str(cfg["template"]).format(*match.groups())

    slug = _first_group(match)
    if not slug or slug.lower() in RESERVED_SLUGS:
        return None
    return str(cfg["template"]).format(slug)


def match_ats(text: str) -> Tuple[Optional[str], Optional[str]]:
    lower = text.lower()
    for ats, cfg in ATS_CONFIG.items():
        if any(domain in lower for domain in cfg["domains"]):
            clean = reconstruct_url(text, ats)
            if clean:
                return ats, clean
    return None, None


def to_snake_case(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).strip().lower()).strip("_")


async def scrape_page(page: Page, url: str) -> Tuple[str, Optional[str]]:
    network_hits: list[str] = []
    seen_hits: set[str] = set()

    def reset_hits():
        # Discard providers loaded by an error document before retrying.
        network_hits.clear()
        seen_hits.clear()

    def on_request(request):
        req_url = request.url
        if req_url not in seen_hits:
            seen_hits.add(req_url)
            network_hits.append(req_url)

    page.on("request", on_request)
    try:
        response = await navigate_pending(page, url, timeout=NAV_TIMEOUT, before_retry=reset_hits)
        # Playwright resolves goto even for HTTP error pages.
        if response is None or response.status >= 400:
            logger.warning("Could not scan %s (HTTP %s)", url, response.status if response else "no response")
            return "Error", None
        ats, clean = match_ats(page.url)
        if ats:
            return ats, clean

        # Allow client-side embeds/iframes a brief window to fire requests.
        await page.wait_for_timeout(SETTLE_MS)
        for hit in network_hits:
            ats, clean = match_ats(hit)
            if ats:
                return ats, clean

        for found in extract_urls_from_html(await page.content()):
            ats, clean = match_ats(found)
            if ats:
                return ats, clean
        return "Unknown", None
    except PageGone:
        return "Gone", None
    except Exception as exc:
        logger.debug("Error loading %s: %s", url, exc)
        return "Error", None
    finally:
        page.remove_listener("request", on_request)


async def run() -> None:
    from playwright.async_api import async_playwright

    supabase = create_supabase_from_env()
    companies = fetch_all_rows(
        lambda: supabase.table("companies")
        .select("id,name,homepage_url,careers_url,status")
        .order("id")
    )
    if not companies:
        logger.error("No companies found in companies table.")
        return

    ats_rows = fetch_all_rows(
        lambda: supabase.table("ats_website").select("company_id, ats_url").order("company_id")
    )
    existing_ids = {str(r["company_id"]) for r in ats_rows if r.get("company_id") is not None}

    def _norm_url(url):
        cleaned = str(url or "").strip().lower()
        cleaned = re.sub(r"^https?://(?:www\.)?", "", cleaned)
        return cleaned.rstrip("/")

    existing_ats_urls = {_norm_url(r["ats_url"]) for r in ats_rows if r.get("ats_url")}
    existing_homepages = {
        _norm_url(c["homepage_url"])
        for c in companies
        if str(c["id"]) in existing_ids and c.get("homepage_url")
    }

    def mark_not_found(company_id: str, url: str, status: str):
        result = retry_call(
            lambda: supabase.table("companies")
            .update({"status": status})
            .eq("id", company_id)
            .eq("careers_url", url)
            .execute()
        )
        if not result.data:
            raise RuntimeError("No matching company updated")

    stats = Counter()
    pending = []
    for c in companies:
        if not is_valid_url(c.get("careers_url")):
            continue
        if c.get("status") is not None and str(c["status"]).strip() != "":
            continue
        if str(c["id"]) in existing_ids:
            continue
        homepage = _norm_url(c.get("homepage_url"))
        if homepage and homepage in existing_homepages:
            try:
                mark_not_found(str(c["id"]), c["careers_url"], "duplicate company")
                stats["duplicate_company"] += 1
            except Exception as exc:
                logger.error("Failed marking duplicate company %s: %s", c.get("name"), exc)
                stats["save_failed"] += 1
            continue
        pending.append(c)

    logger.info("Pending companies to detect ATS: %d", len(pending))
    if not pending:
        if stats["save_failed"]:
            raise RuntimeError(f"{stats['save_failed']} database writes failed")
        return

    sem = asyncio.Semaphore(MAX_PAGES)
    ats_url_lock = asyncio.Lock()

    def save_match(company_id: str, ats_name: str, ats_url: str, code_name: str):
        retry_call(
            lambda: supabase.table("ats_website")
            .insert(
                {
                    "company_id": company_id,
                    "ats_name": ats_name,
                    "ats_url": ats_url,
                    "code_name": code_name,
                }
            )
            .execute()
        )
        retry_call(
            lambda: supabase.table("companies")
            .update({"status": STATUS_SCANNED})
            .eq("id", company_id)
            .execute()
        )

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(ignore_https_errors=True)
        await context.route("**/*", block_non_essential_resources_async)

        async def worker(row):
            async with sem:
                company_id = str(row["id"])
                company_name = row.get("name") or ""
                page = await context.new_page()
                try:
                    ats, clean = await scrape_page(page, row["careers_url"])
                finally:
                    await page.close()

                if ats == "Error":
                    # Leave status unset so transient timeouts/errors retry next run.
                    stats["errors"] += 1
                    return
                if ats != "Unknown" and clean:
                    norm_ats = _norm_url(clean)
                    async with ats_url_lock:
                        if norm_ats in existing_ats_urls:
                            is_dup_ats = True
                        else:
                            is_dup_ats = False
                            existing_ats_urls.add(norm_ats)
                    if is_dup_ats:
                        try:
                            await asyncio.to_thread(mark_not_found, company_id, row["careers_url"], "duplicate ats")
                            stats["duplicate_ats"] += 1
                            logger.info("SKIP duplicate ATS %s -> %s (%s)", company_name, ats, clean)
                        except Exception as exc:
                            logger.error("Failed marking duplicate ATS for %s: %s", company_name, exc)
                            stats["save_failed"] += 1
                        return
                    code_name = f"{to_snake_case(company_name)}_{to_snake_case(ats)}"
                    try:
                        await asyncio.to_thread(save_match, company_id, ats, clean, code_name)
                        stats["matched"] += 1
                        logger.info("MATCH %s -> %s (%s)", company_name, ats, clean)
                    except Exception as exc:
                        async with ats_url_lock:
                            existing_ats_urls.discard(norm_ats)
                        logger.error("Failed saving match for %s: %s", company_name, exc)
                        stats["save_failed"] += 1
                else:
                    try:
                        status = "careers page gone" if ats == "Gone" else STATUS_NOT_FOUND
                        await asyncio.to_thread(mark_not_found, company_id, row["careers_url"], status)
                        stats["gone" if ats == "Gone" else "not_found"] += 1
                    except Exception as exc:
                        logger.error("Failed updating status for %s: %s", company_name, exc)
                        stats["save_failed"] += 1

        try:
            await asyncio.gather(*(worker(row) for row in pending))
        finally:
            await context.close()
            await browser.close()

    logger.info("Finished ATS detection: %s", dict(stats))
    if stats["errors"] == len(pending):
        raise RuntimeError("All ATS scans failed; companies remain pending")
    if stats["save_failed"]:
        raise RuntimeError(f"{stats['save_failed']} database writes failed")


if __name__ == "__main__":
    asyncio.run(run())
