"""Shared stdlib-first helpers for Level 1-4 and Sustainability scrapers."""

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import unescape
import json
import os
import random
import re
import time
from urllib.parse import urljoin, urlparse, urlsplit

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

INVALID_HREFS = {"", "na", "n/a", "none", "null", "#"}
BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}

_RELATIVE_DATE_RE = re.compile(
    r"\b(?:(\d+|an?|one)\s*(\+)?\s*(min(?:ute)?s?|hours?|hrs?|days?|weeks?|wks?|months?|mos?|years?|yrs?)\s*(\+)?\s+ago)\b",
    re.IGNORECASE,
)
_UNIT_DAYS = {
    "min": 0,
    "minute": 0,
    "hr": 0,
    "hour": 0,
    "day": 1,
    "wk": 7,
    "week": 7,
    "mo": 30,
    "month": 30,
    "yr": 365,
    "year": 365,
}
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?![\d-])")

_DMY_FORMATS = (
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%m/%d/%Y",
    "%m-%d-%Y",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%b %d %Y",
    "%B %d %Y",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%d-%b-%Y",
    "%d-%B-%Y",
    "%d-%b-%y",
    "%d-%m-%y",
    "%m-%d-%y",
    "%d/%m/%y",
    "%m/%d/%y",
)
_MDY_FORMATS = (
    "%m/%d/%Y",
    "%m-%d-%Y",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%b %d %Y",
    "%B %d %Y",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%d-%b-%Y",
    "%d-%B-%Y",
    "%m-%d-%y",
    "%d-%m-%y",
    "%m/%d/%y",
    "%d/%m/%y",
)

_NUM = r"(\d+(?:\.\d+)?)"
_RANGE_SEP = r"(?:\s*[-–—]\s*|\s+to\s+|(?<=\d)to(?=\d))"
_EXP_RANGE_RE = re.compile(
    rf"(?:min(?:imum)?\s*)?{_NUM}\s*(?:years?|yrs?)?{_RANGE_SEP}(?:max(?:imum)?\s*)?{_NUM}\s*(?:years?|yrs?)",
    re.IGNORECASE,
)
_EXP_BARE_RANGE_RE = re.compile(
    rf"(?:min(?:imum)?\s*)?{_NUM}\s*(?:[-–—]|\bto\b)\s*(?:max(?:imum)?\s*)?{_NUM}",
    re.IGNORECASE,
)
_EXP_UPTO_RE = re.compile(
    rf"(?:(?:up\s*to|less\s*than|under|max(?:imum)?|no\s+more\s+than)\s*{_NUM}\s*(?:years?|yrs?)|{_NUM}\s*(?:years?|yrs?)\s+or\s+less)",
    re.IGNORECASE,
)
_EXP_MIN_RE = re.compile(r"(?:min(?:imum)?|at\s*least|over|more\s*than)?\s*" + _NUM + r"\s*\+?\s*(?:years?|yrs?)", re.IGNORECASE)
_EXP_PLUS_RE = re.compile(r"\b" + _NUM + r"\s*\+", re.IGNORECASE)
_MONTHS_TO_YEARS_RE = re.compile(rf"(\d+)\s*months?{_RANGE_SEP}{_NUM}\s*(?:years?|yrs?)", re.IGNORECASE)
_MONTHS_RANGE_RE = re.compile(rf"{_NUM}\s*(?:months?|mos?)?{_RANGE_SEP}{_NUM}\s*(?:months?|mos?)", re.IGNORECASE)
_MONTHS_UPTO_RE = re.compile(
    rf"(?:(?:up\s*to|less\s*than|under|max(?:imum)?|no\s+more\s+than)\s*{_NUM}\s*(?:months?|mos?)|{_NUM}\s*(?:months?|mos?)\s+or\s+less)",
    re.IGNORECASE,
)
_MONTHS_MIN_RE = re.compile(
    rf"(min(?:imum)?|at\s*least|over|more\s*than)?\s*{_NUM}\s*(\+)?\s*(?:months?|mos?)",
    re.IGNORECASE,
)
_ISO_DATE_STRIP_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_FOUR_DIGIT_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")

_SUSTAINABILITY_TERMS = (
    r"sustainab\w*",
    r"esg",
    r"csr",
    r"corporate\s+social\s+responsibility",
    r"climate",
    r"carbon",
    r"net[\s-]?zero",
    r"decarboni[sz]\w*",
    r"ghg",
    r"greenhouse\s+gas",
    r"emissions?",
    r"scope\s*[123]",
    r"csrd",
    r"brsr",
    r"tcfd",
    r"tnfd",
    r"issb",
    r"sbti",
    r"gri",
    r"global\s+reporting\s+initiative",
    r"cdp",
    r"carbon\s+disclosure\s+project",
    r"sasb",
    r"cbam",
    r"lca",
    r"life[\s-]?cycle\s+assessment",
    r"energy\s+transition",
    r"solar",
    r"photovoltaic",
    r"\bpv\b",
    r"wind\s+(?:energy|power|farm|turbine|project|analyst|technician|operations|lead|resource\w*|engineer\w*)",
    r"(?:offshore|onshore)\s+wind",
    r"renewable\w*",
    r"clean[\s-]?tech",
    r"clean[\s-]?energy",
    r"green\s+(?:energy|hydrogen|buildings?|finance|bonds?|tech|supply|manufacturing|mobility)",
    r"hydrogen",
    r"hydropower",
    r"geothermal",
    r"biomass",
    r"biogas",
    r"biofuel\w*",
    r"bess",
    r"energy\s+storage",
    r"battery\s+(?:storage|pack|cells?|management|recycling|engineer\w*)",
    r"electric\s+vehicle\w*",
    r"\bev\b",
    r"charging\s+infrastructure",
    r"energy\s+efficiency",
    r"microgrid\w*",
    r"smart\s+grid",
    r"leed",
    r"breeam",
    r"circular\s+(?:economy|design)",
    r"recycling",
    r"e[\s-]?waste",
    r"(?:hazardous|solid|zero)\s+waste",
    r"waste\s+(?:management|water|to[\s-]?energy|diversion|reduction|engineer\w*)",
    r"landfill",
    r"wastewater",
    r"stormwater",
    r"groundwater",
    r"effluent",
    r"desalination",
    r"hydrolog\w*",
    r"hydrogeolog\w*",
    r"water\s+(?:analyst|consultant|specialist|infrastructure|management|treatment|stewardship|resources?|conservation|quality|engineer\w*|utility|plant)",
    r"\behs\b",
    r"\bqhse\b",
    r"\bhse\b",
    r"\bhsse\b",
    r"industrial\s+hygien\w*",
    r"process\s+safety",
    r"environment(?:al)?[\s,&/]+health[\s,&/]+(?:and\s+)?safety",
    r"health[\s,&/]+safety[\s,&/]+(?:and\s+)?environment(?:al)?",
    r"environmental[\s,&/]+(?:and\s+)?social",
    r"environmental\s+(?:educator|economist|researcher|attorney|director|vp|technician|associate|advis[eo]r|intern|counsel|affairs|health|management|engineer\w*|scientist|consultant|impact|compliance|planner|specialist|analyst|manager|officer|auditor|coordinator|lead|executive|head|permitting|protection)",
    r"\beia\b",
    r"biodiversity",
    r"ecolog\w*",
    r"ecosystem\s+(?:restoration|conservation|management|services)",
    r"occupational\s+health",
    r"hazardous\s+materials?",
    r"soil\s+(?:scientist|science|engineer\w*|health|conservation|remediation)",
    r"forestry",
    r"reforestation",
    r"afforestation",
    r"wildlife",
    r"habitat",
    r"conservation\s+(?:officer|scientist|biologist|manager|specialist|lead|coordinator|engineer\w*)",
    r"pollution",
    r"remediation",
    r"air\s+quality",
    r"gis",
    r"sustainable\s+agriculture",
    r"agritech",
    r"regenerative\s+ag\w*",
    r"impact\s+(?:investing|assessment|measurement|finance)",
)
SUSTAINABILITY_RE = re.compile(
    r"(?<!\w)(?:" + "|".join(_SUSTAINABILITY_TERMS) + r")(?!\w)",
    re.IGNORECASE,
)


def requisition(url):
    """Recognize only stable, tenant-scoped ATS identifiers. Preserve other URLs."""
    try:
        parsed = urlsplit(url or "")
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.netloc.lower() != host:
        return None
    if re.fullmatch(r"[a-z0-9-]+\.zohorecruit\.(?:in|com|eu)", host):
        match = re.match(r"/jobs/[^/]+/(\d{10,})(?:/|$)", parsed.path, re.IGNORECASE)
        if match:
            return ("zoho", host, match[1])
    if host == "jobs.smartrecruiters.com":
        match = re.match(r"/([^/]+)/(\d{10,})(?:-|/|$)", parsed.path)
        if match:
            return ("smart", match[1].lower(), match[2])
    return None


def vehicle_finance_title(title):
    return bool(re.search(
        r"\b(?:car finance|(?:new|used) car|passenger vehicle|auto (?:loans?|finance)|"
        r"vehicle finance|pv (?:finance|loans?)|commercial vehicle|cv finance)\b"
        r"|\b(?:collections|branch|regional|area|credit|relationship|sales)\b.*\bpv\b",
        title or "", re.I
    ) and not re.search(
        r"\b(?:solar|photovoltaic|rooftop|bess|renewable\w*|clean[\s-]?energy|electric vehicles?|EV|ESG|green finance)\b",
        title or "", re.I
    ))


def is_sustainability_title(title: str) -> bool:
    if not title:
        return False
    return not vehicle_finance_title(str(title)) and bool(SUSTAINABILITY_RE.search(str(title)))


def create_supabase_from_env():
    from supabase import create_client

    url = (os.getenv("SUPABASE_URL") or "").strip()
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip() or (os.getenv("SUPABASE_KEY") or "").strip()
    if not url or not key:
        raise ValueError("Missing SUPABASE_URL or SUPABASE_KEY in environment variables.")
    return create_client(url, key)


def retry_call(fn, attempts=4, base_delay=1.0):
    last_exc = None
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            code = str(getattr(exc, "code", ""))
            if code.startswith(("22", "23", "42", "PGRST")) or attempt == attempts - 1:
                raise
            time.sleep(base_delay * (2**attempt))
    raise last_exc


def fetch_all_rows(query_factory, page_size=1000):
    """Paginate a PostgREST query factory (callable returning a fresh builder)."""
    rows = []
    offset = 0
    while True:
        res = retry_call(lambda o=offset: query_factory().range(o, o + page_size - 1).execute())
        batch = res.data if res and res.data is not None else None
        if batch is None:
            raise RuntimeError("Missing Supabase response while paginating")
        rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return rows


def load_existing_urls(supabase, table, column="job_url"):
    rows = fetch_all_rows(lambda: supabase.table(table).select(column).order(column))
    return {r[column] for r in rows if r.get(column)}


def upsert_jobs_batched(supabase, table, jobs, batch_size=50, on_conflict="job_url", ignore_duplicates=False):
    """Upsert jobs in batches with row-level fallback so one bad row never drops a batch."""
    deduped = dedupe_by_url(jobs, key="job_url")
    saved = 0
    failed = 0
    for i in range(0, len(deduped), batch_size):
        batch = deduped[i : i + batch_size]
        try:
            res = retry_call(
                lambda b=batch: supabase.table(table)
                .upsert(b, on_conflict=on_conflict, ignore_duplicates=ignore_duplicates)
                .execute()
            )
            if ignore_duplicates and res is not None and isinstance(getattr(res, "data", None), list):
                saved += len(res.data)
            else:
                saved += len(batch)
        except Exception as exc:
            if not str(getattr(exc, "code", "")).startswith(("22", "23")):
                raise
            if len(batch) == 1:
                print(f"::error::Upsert failed for {batch[0].get('job_url')}: {exc}")
                failed += 1
                continue
            for row in batch:
                try:
                    res = retry_call(
                        lambda r=row: supabase.table(table)
                        .upsert([r], on_conflict=on_conflict, ignore_duplicates=ignore_duplicates)
                        .execute()
                    )
                    if ignore_duplicates and res is not None and isinstance(getattr(res, "data", None), list):
                        saved += len(res.data)
                    else:
                        saved += 1
                except Exception as row_exc:
                    if not str(getattr(row_exc, "code", "")).startswith(("22", "23")):
                        raise
                    print(f"::error::Upsert failed for {row.get('job_url')}: {row_exc}")
                    failed += 1
    return saved, failed


class SustainabilityBatch:
    """Track every submitted batch even when a detail worker catches exceptions."""

    def __init__(self, supabase, size, *, ignore_duplicates=False):
        self.supabase = supabase
        self.size = size
        self.ignore_duplicates = ignore_duplicates
        self.pending = []
        self.saved = 0
        self.failed = 0

    async def add(self, row):
        self.pending.append(row)
        if len(self.pending) >= self.size:
            await self.flush()

    async def flush(self):
        if not self.pending:
            return
        # Detach before yielding so concurrent workers cannot submit these rows twice.
        rows, self.pending = self.pending, []
        try:
            saved, failed = await asyncio.to_thread(
                upsert_jobs_batched, self.supabase, "jobs_sustain", rows,
                batch_size=self.size, ignore_duplicates=self.ignore_duplicates,
            )
        except Exception as exc:
            self.failed += len(rows)
            print(f"::error::Could not confirm {len(rows)} sustainability writes ({type(exc).__name__})")
        else:
            self.saved += saved
            self.failed += failed

    async def finish(self):
        await self.flush()
        return self.saved, self.failed


def clean_text(text) -> str:
    """Collapse horizontal whitespace while keeping paragraph/line boundaries."""
    if text is None:
        return ""
    s = unescape(str(text)).replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    lines = []
    for raw_line in s.split("\n"):
        line = re.sub(r"[ \t\f\v]+", " ", raw_line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def html_to_text(html) -> str:
    if not html:
        return ""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(str(html), "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    for tag in soup.find_all(["p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6"]):
        tag.insert_before("\n")
        tag.insert_after("\n")
    return clean_text(soup.get_text(" "))


def safe_url(base: str, href) -> str | None:
    if href is None:
        return None
    raw = str(href).strip()
    if raw.lower() in INVALID_HREFS:
        return None
    low = raw.lower()
    if low.startswith(("javascript:", "mailto:", "tel:", "data:")):
        return None
    joined = urljoin(base, raw) if base else raw
    parsed = urlparse(joined)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return joined


def dedupe_by_url(jobs, key="job_url"):
    seen = set()
    out = []
    for job in jobs:
        url = (job.get(key) or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(job)
    return out


def parse_posted_date(value, prefer_day_first=True, now=None) -> str | None:
    """Return YYYY-MM-DD in UTC, or None when unparseable or in the future."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in INVALID_HREFS:
        return None

    ref_dt = now or datetime.now(timezone.utc)
    ref = (ref_dt.astimezone(timezone.utc) if ref_dt.tzinfo else ref_dt).date()
    low = text.lower()

    iso = _ISO_DATE_RE.search(text)
    if iso:
        try:
            parsed = datetime(int(iso.group(1)), int(iso.group(2)), int(iso.group(3))).date()
        except ValueError:
            return None
        if parsed <= ref:
            return parsed.isoformat()

    rel = _RELATIVE_DATE_RE.search(low)
    if rel:
        raw_num, plus_left, raw_unit, plus_right = rel.group(1), rel.group(2), rel.group(3).lower(), rel.group(4)
        plus = plus_left or plus_right
        # "30+ days ago" hides the true age; anchoring to today-30 lets it expire naturally on first insert.
        amount = 1 if raw_num in ("a", "an", "one") else int(raw_num)
        unit_key = raw_unit.rstrip("s")
        days = amount * _UNIT_DAYS.get(unit_key, _UNIT_DAYS.get(raw_unit, 1))
        if plus and unit_key == "day" and amount >= 30:
            days = amount
        try:
            parsed = ref - timedelta(days=days)
            return parsed.isoformat() if parsed <= ref else None
        except OverflowError:
            return None

    if any(tok in low for tok in ("just now", "moments ago", "less than an hour")) or re.search(r"\btoday\b", low):
        return ref.isoformat()
    if re.search(r"\byesterday\b", low):
        return (ref - timedelta(days=1)).isoformat()

    cleaned = re.sub(r"(?i)^(?:posted(?:\s+on)?|published(?:\s+on)?|date\s+posted)\s*:?\s*", "", text)
    cleaned = re.sub(r"(\d+)(?:st|nd|rd|th)\b", r"\1", cleaned, flags=re.IGNORECASE).strip(" ,")
    cleaned = re.sub(r"\s+", " ", cleaned)

    formats = _DMY_FORMATS if prefer_day_first else _MDY_FORMATS
    for fmt in formats:
        try:
            parsed = datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
        if parsed <= ref:
            return parsed.isoformat()
    return None


def parse_experience_range(text) -> tuple[int | None, int | None]:
    if not text:
        return None, None
    s = str(text).strip()
    if not s or s.lower() in INVALID_HREFS:
        return None, None

    s_clean = _FOUR_DIGIT_YEAR_RE.sub("", _ISO_DATE_STRIP_RE.sub("", s)).strip()
    if not s_clean:
        return None, None

    m = _MONTHS_TO_YEARS_RE.search(s_clean)
    if m:
        hi = int(float(m.group(2)))
        if hi <= 40:
            return 0, hi

    if re.search(r"\b(?:months?|mos?)\b", s_clean, re.IGNORECASE) and not re.search(r"\b(?:years?|yrs?)\b", s_clean, re.IGNORECASE):
        m = _MONTHS_RANGE_RE.search(s_clean)
        if m:
            lo_m, hi_m = int(float(m.group(1))), int(float(m.group(2)))
            if hi_m < lo_m:
                return None, None
            return lo_m // 12, hi_m // 12
        m = _MONTHS_UPTO_RE.search(s_clean)
        if m:
            val_m = int(float(m.group(1) or m.group(2)))
            return 0, val_m // 12
        m = _MONTHS_MIN_RE.search(s_clean)
        if m:
            qualifier, raw_val, plus = m.group(1), m.group(2), m.group(3)
            yrs = int(float(raw_val)) // 12
            if yrs > 0 and (qualifier or plus):
                return yrs, None
            return yrs, yrs
        return 0, 0

    m = _EXP_RANGE_RE.search(s_clean)
    if m:
        lo, hi = int(float(m.group(1))), int(float(m.group(2)))
        if lo <= 40 and hi <= 40:
            return (lo, hi) if hi >= lo else (None, None)

    m = _EXP_BARE_RANGE_RE.fullmatch(s_clean)
    if m:
        lo, hi = int(float(m.group(1))), int(float(m.group(2)))
        if lo <= 40 and hi <= 40:
            return (lo, hi) if hi >= lo else (None, None)

    m = _EXP_UPTO_RE.search(s_clean)
    if m:
        hi = int(float(m.group(1) or m.group(2)))
        if hi <= 40:
            return 0, hi

    m = _EXP_MIN_RE.search(s_clean) or _EXP_PLUS_RE.search(s_clean)
    if m:
        val = int(float(m.group(1)))
        if val <= 40:
            if re.search(r"\b(?:fresher|entry[\s-]?level|no\s+experience)\b", s, re.IGNORECASE) and not re.search(r"\+|min(?:imum)?|at\s*least|over|more\s*than", s_clean, re.IGNORECASE):
                return 0, val
            return val, None

    if re.search(r"\b(?:fresher|entry[\s-]?level|no\s+experience)\b", s, re.IGNORECASE):
        return 0, 0
    return None, None


def smart_browser_location(listing, detail):
    """Keep geographic restrictions when one source only reports remote work."""
    listing = clean_text(listing)
    detail = clean_text(detail)
    if not listing or not detail:
        return listing or detail or None
    if listing.lower() == "remote":
        return detail if re.search(r"\bremote\b", detail, re.I) else f"Remote, {detail}"
    if detail.lower() == "remote" and not re.search(r"\bremote\b", listing, re.I):
        return f"Remote, {listing}"
    if detail.lower().removeprefix("remote, ").startswith(listing.lower().removeprefix("remote, ") + ","):
        if listing.lower().startswith("remote, ") and not detail.lower().startswith("remote, "):
            return f"Remote, {detail}"
        return detail
    return listing


def smart_location(loc, previous=None):
    """A partial SmartRecruiters detail must not erase the listing's country."""
    if not isinstance(loc, dict):
        return previous
    country = str(loc.get("country") or "").strip()
    if not country and previous and previous.lower() != "remote":
        if loc.get("remote") and not previous.lower().startswith("remote"):
            return f"Remote, {previous}"
        return previous
    if country.lower() in {"in", "ind", "india"}:
        country = "India"
    elif len(country) == 2:
        # Persist the name and code together so state abbreviations in
        # free-form locations (e.g. Mumbai, MH) remain distinguishable.
        import pycountry

        country = country.upper()
        match = pycountry.countries.get(alpha_2=country)
        if match:
            country = f"{match.name} ({country})"
    parts = [loc.get("city"), loc.get("region"), country]
    text = ", ".join(str(p).strip() for p in parts if p and str(p).strip())
    if loc.get("remote") or re.match(r"^remote(?:,|$)", previous or "", re.I):
        if re.match(r"^remote(?:,|$)", text, re.I):
            return text
        return f"Remote, {text}" if text else "Remote"
    return text or previous


def normalize_job_type(job_type, default=None):
    if not job_type or not isinstance(job_type, str):
        return default
    jt = job_type.strip().lower().replace("_", " ")
    if not jt or jt in INVALID_HREFS:
        return default
    if re.search(r"\b(?:intern(?:ship)?|trainee|apprentice)\b", jt):
        return "Internship"
    if jt == "training":
        return "Contractor"
    if re.search(r"\b(?:freelance|contract(?:or|ual)?|fixed[\s-]+term|part[\s-]?time|temporary|temp|fractional|consultant)\b", jt):
        return "Contractor"
    if re.search(r"\b(?:full[\s-]?time|permanent|regular)\b", jt):
        return "Full Time"
    return default


class PageGone(Exception):
    """The pending URL repeatedly returned an explicit removal signal."""


_CLOSED_HEADING = re.compile(
    r"(?:this )?(?:job(?: posting)?|position|vacancy|listing|opening) "
    r"(?:(?:is )?no longer (?:available|open|accepting applications)|"
    r"(?:(?:has been|is|has) )?(?:closed|filled|expired|removed))[.!]?",
    re.I,
)
_CHALLENGE_RE = re.compile(
    r"\b(?:just a moment|verify you are human|attention required|"
    r"checking your browser|security check|access denied|bot verification|captcha)\b",
    re.I,
)
_EMPTY_BOARD_RE = re.compile(
    r"\b(?:0\s+open\s+(?:jobs?|positions?|openings?|vacancies)|"
    r"no\s+(?:open\s+)?(?:jobs?|positions?|openings?|vacancies)\s+"
    r"(?:found|available|right now|at this time|at the moment))\b",
    re.I,
)
CHALLENGE_SELECTOR = (
    'iframe[src*="challenges.cloudflare.com"]:visible, '
    ".cf-turnstile:visible, #challenge-form:visible"
)


ACCESS_ISSUE_REASONS = frozenset(
    {"login_redirect", "challenge", "not_allowed", "http_401", "http_403"}
)


def http_block_reason(status) -> str | None:
    return f"http_{status}" if status in (401, 403) else None


def classify_page_issue(
    url: str,
    title: str = "",
    headings=(),
    body_text: str = "",
    *,
    challenge_visible: bool = False,
    board: bool = False,
) -> str:
    """Classify why a rendered page lacked expected job selectors."""
    if challenge_visible or _CHALLENGE_RE.search(title or "") or any(_CHALLENGE_RE.search(h or "") for h in headings):
        return "challenge"
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if (
        re.search(r"/(?:login|signin|sign-in)(?:/|$)", path)
        or host.endswith(".okta.com")
        or host == "login.microsoftonline.com"
    ):
        return "login_redirect"
    if host.endswith((".darwinbox.in", ".darwinbox.com")) and path.rstrip("/").endswith(
        "/error-page/not-allowed"
    ):
        return "not_allowed"
    if board and _EMPTY_BOARD_RE.search(body_text or ""):
        return "empty"
    return "timeout"


async def has_closed_heading(page) -> bool:
    # Zoho puts "Sorry," in the h2 and the actual closure notice in an h4.
    headings = await page.locator(
        "h1:visible, h2:visible, [role=alert]:visible, div.sorry-block > h4:visible"
    ).all_inner_texts()
    return any(_CLOSED_HEADING.fullmatch(clean_text(text)) for text in headings)


async def confirm_rendered_closure(
    page, url, *, timeout, wait_selector="h1:visible, h2:visible, [role=alert]:visible"
) -> None:
    """Confirm client-side SPA closure twice more (3 total checks) before raising PageGone."""
    for attempt in range(2):
        await asyncio.sleep(2**attempt)
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        except Exception:
            return
        if response is None:
            return
        if response.status in (404, 410):
            continue
        if response.status != 200:
            return
        try:
            await page.wait_for_selector(wait_selector, timeout=10000)
            if not await has_closed_heading(page):
                await page.wait_for_timeout(1500)
                if not await has_closed_heading(page):
                    return
        except Exception:
            return
    raise PageGone(url)


def zoho_board_state(soup) -> str:
    """Return 'rendered', 'challenge', or 'shell' for a parsed Zoho board document."""
    if soup is None:
        return "shell"
    if soup.select_one("tr.jobDetailRow, div.cw-filter-joblist"):
        return "rendered"
    title = clean_text(soup.title.get_text(" ", strip=True)) if soup.title else ""
    headings = [clean_text(h.get_text(" ", strip=True)) for h in soup.select("h1, h2")]
    if classify_page_issue("", title, headings) == "challenge":
        return "challenge"
    body_text = clean_text((soup.body or soup).get_text(" ", strip=True))
    return "rendered" if _EMPTY_BOARD_RE.search(body_text) else "shell"


def inspect_page_issue(page, *, board: bool = False) -> tuple[str, str]:
    try:
        title = clean_text(page.title())
    except Exception:
        title = ""
    try:
        headings = page.locator("h1:visible, h2:visible, [role=alert]:visible").all_inner_texts()
    except Exception:
        headings = ()
    try:
        challenge_visible = page.locator(CHALLENGE_SELECTOR).count() > 0
    except Exception:
        challenge_visible = False
    body_text = ""
    if board:
        try:
            body_text = clean_text(page.locator("body").inner_text(timeout=2000)[:8000])[:4000]
        except Exception:
            body_text = ""
    url = getattr(page, "url", "")
    reason = classify_page_issue(
        url if isinstance(url, str) else "", title, headings, body_text, challenge_visible=challenge_visible, board=board
    )
    return reason, title[:120]


async def inspect_page_issue_async(page, *, board: bool = False) -> tuple[str, str]:
    try:
        title = clean_text(await page.title())
    except Exception:
        title = ""
    try:
        headings = await page.locator("h1:visible, h2:visible, [role=alert]:visible").all_inner_texts()
    except Exception:
        headings = ()
    try:
        challenge_visible = await page.locator(CHALLENGE_SELECTOR).count() > 0
    except Exception:
        challenge_visible = False
    body_text = ""
    if board:
        try:
            body_text = clean_text((await page.locator("body").inner_text(timeout=2000))[:8000])[:4000]
        except Exception:
            body_text = ""
    url = getattr(page, "url", "")
    reason = classify_page_issue(
        url if isinstance(url, str) else "", title, headings, body_text, challenge_visible=challenge_visible, board=board
    )
    return reason, title[:120]


async def navigate_pending(page, url, *, timeout, job_detail=False, before_retry=None):
    """Confirm removal three times. Transport errors and blank pages never prove closure."""
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(2 ** (attempt - 1))
            if before_retry:
                before_retry()
        response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        if response is None:
            return None
        missing = response.status in (404, 410)
        if job_detail and response.status == 200:
            missing = await has_closed_heading(page)
        if not missing:
            return response
    raise PageGone(url)


def block_non_essential_resources(route):
    if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
        route.abort()
    else:
        route.continue_()


async def block_non_essential_resources_async(route):
    if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
        await route.abort()
    else:
        await route.continue_()


VALID_SCRAPE_STATUSES = frozenset({"success", "empty", "failed"})
VALID_POLL_FREQUENCIES = frozenset({"daily", "weekly", "paused"})


def sanitize_log_url(url) -> str:
    """Strip query string and fragment before printing URLs to logs."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    return raw.split("?", 1)[0].split("#", 1)[0]


def retry_after_delay(response, attempt: int, *, base: float = 1.0, cap: float = 30.0) -> float:
    """Compute exponential backoff with jitter, honoring numeric Retry-After headers."""
    delay = None
    headers = getattr(response, "headers", None)
    if headers:
        raw = headers.get("Retry-After")
        if raw is not None:
            try:
                parsed = float(str(raw).strip())
                if parsed > 0:
                    delay = min(cap, max(0.5, parsed))
            except (TypeError, ValueError):
                delay = None
    if delay is None:
        delay = min(cap, base * (2**attempt))
    return min(cap, delay + random.uniform(0.1, 0.75))


def apply_poll_holds(db, rows, source):
    """Only skip a repeat visit. A missing view or an outage must not cost coverage."""
    try:
        result = db.table("board_poll_holds").select("board,reason").eq("src", source).execute()
        holds = {r["board"]: r["reason"] for r in result.data}
    except Exception as exc:
        print(f"::warning::Using configured schedules for {source} ({type(exc).__name__})")
        return rows
    kept = []
    for row in rows:
        reason = holds.get(str(row.get("id")))
        if reason and (row.get("poll_frequency") or "daily") == "daily":
            print(f"Deferring repeat {source} poll for {row['id']} ({reason})")
        else:
            kept.append(row)
    return kept


def filter_boards_to_poll(rows, now=None):
    """Respect poll_frequency: daily (default when absent/null), weekly (Mondays UTC), or paused."""
    now = now or datetime.now(timezone.utc)
    weekly_window = now.weekday() == 0
    selected = []
    paused = 0
    off_schedule = 0
    for row in rows:
        raw_freq = row.get("poll_frequency")
        freq = str(raw_freq).strip().lower() if raw_freq not in (None, "") else "daily"
        if freq not in VALID_POLL_FREQUENCIES:
            print(f"::warning::Unknown poll_frequency {freq!r} for board {row.get('id')}; treating as daily.")
            freq = "daily"
        if freq == "paused":
            paused += 1
        elif freq == "weekly" and not weekly_window:
            off_schedule += 1
        else:
            selected.append(row)
    if paused or off_schedule:
        print(f"Skipping {paused} paused and {off_schedule} off-schedule weekly boards (poll_frequency).")
    return selected


def _is_missing_poll_frequency_error(exc: Exception) -> bool:
    code = str(getattr(exc, "code", "") or "").upper()
    msg = str(exc).lower()
    if code == "42703" and "poll_frequency" in msg:
        return True
    if code == "PGRST204" and "poll_frequency" in msg:
        return True
    return "poll_frequency" in msg and (
        "does not exist" in msg or "could not find" in msg or "schema cache" in msg
    )


def fetch_sustain_companies(supabase, fetch_fn=fetch_all_rows) -> list[dict]:
    """Load companies_sustain rows, falling back cleanly if poll_frequency column is absent."""
    base_cols = "id, company_name, jobs_page_url, ats_detected"
    try:
        rows = fetch_fn(
            lambda: supabase.table("companies_sustain")
            .select(f"{base_cols}, poll_frequency")
            .order("id")
        )
    except Exception as exc:
        if not _is_missing_poll_frequency_error(exc):
            raise
        print("::warning::companies_sustain.poll_frequency column absent; defaulting all boards to daily.")
        rows = fetch_fn(lambda: supabase.table("companies_sustain").select(base_cols).order("id"))
    return apply_poll_holds(supabase, rows, "jobs_sustain")


_MULTI_TENANT_ATS_HOSTS = frozenset(
    {
        "jobs.smartrecruiters.com",
        "careers.smartrecruiters.com",
        "apply.workable.com",
        "jobs.workable.com",
        "jobs.lever.co",
        "jobs.eu.lever.co",
        "boards.greenhouse.io",
        "boards.eu.greenhouse.io",
        "job-boards.greenhouse.io",
        "jobs.ashbyhq.com",
    }
)
_BOARD_LOCALE_RE = re.compile(r"^[a-z]{2}(?:-[A-Za-z]{2})?$")


def scrape_board_key(url) -> tuple[str, ...] | None:
    """Normalize an ATS board URL to a collision-free matching key for ats_website lookup."""
    if not url or not isinstance(url, str):
        return None
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if parsed.scheme not in ("http", "https") or not host:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if host.endswith(".myworkdayjobs.com"):
        if parts and _BOARD_LOCALE_RE.fullmatch(parts[0]):
            parts = parts[1:]
        return (host, parts[0].lower()) if parts else None
    if host.endswith(".myworkdaysite.com"):
        if parts and _BOARD_LOCALE_RE.fullmatch(parts[0]):
            parts = parts[1:]
        if len(parts) >= 3 and parts[0].lower() == "recruiting":
            return (host, parts[1].lower(), parts[2].lower())
        return None
    if host.endswith(".oraclecloud.com"):
        lowered = [p.lower() for p in parts]
        if "sites" in lowered:
            idx = lowered.index("sites")
            if idx + 1 < len(lowered):
                return (host, lowered[idx + 1])
        return None
    if host in _MULTI_TENANT_ATS_HOSTS:
        return (host, parts[0].lower()) if parts else None
    return (host,)


def _telemetry_event(obs: dict, mapping: str) -> dict:
    event = {
        "url": sanitize_log_url(obs.get("url")),
        "status": obs.get("status"),
        "mapping": mapping,
    }
    for key in ("company", "company_sustain_id", "reason", "started_at", "finished_at"):
        val = obs.get(key)
        if val not in (None, ""):
            event[key] = val
    return event


def _emit_telemetry_json(tag: str, label: str, logged: int, unmapped: int, ambiguous: int, events: list[dict]):
    payload = {
        "label": label,
        "logged": logged,
        "unmapped": unmapped,
        "ambiguous": ambiguous,
        "boards": events,
    }
    print(f"{tag}SCRAPE_TELEMETRY_JSON={json.dumps(payload, sort_keys=True)}")


def record_sustain_scrapes(supabase, observations: list[dict], *, label: str = "") -> tuple[int, int]:
    """Record Sustainability observations by ID. Legacy URL-only inputs use ATS mapping.

    Never creates fake ats_website rows and never writes ambiguous or invalid FKs.
    Emits structured SCRAPE_TELEMETRY_JSON covering mapped, unmapped, and ambiguous boards.
    Returns (written_count, unmapped_count).
    """
    if not observations:
        return 0, 0
    tag = f"[{label}] " if label else ""
    identified = [obs for obs in observations if obs.get("company_sustain_id") is not None]
    if identified:
        import uuid
        payload = []
        for obs in identified:
            if obs.get("status") not in VALID_SCRAPE_STATUSES:
                raise ValueError("Invalid sustainability scrape status")
            start = obs.get("started_at") or datetime.now(timezone.utc).isoformat()
            end = obs.get("finished_at") or start
            payload.append(dict(id=str(uuid.uuid4()), company_sustain_id=obs["company_sustain_id"],
                                status=obs["status"], created_at=start, updated_at=end, finished_at=end))
        try:
            retry_call(lambda: supabase.table("scrapes").upsert(payload).execute())
            written = len(payload)
        except Exception as exc:
            print(f"::warning::{tag}Sustainability telemetry failed ({type(exc).__name__})")
            written = 0
        _emit_telemetry_json(tag, label, written, 0, 0,
                             [_telemetry_event(obs, "sustain") for obs in identified])
        legacy = [obs for obs in observations if obs.get("company_sustain_id") is None]
        mapped, missing = record_sustain_scrapes(supabase, legacy, label=label)
        return written + mapped, missing
    try:
        ats_rows = fetch_all_rows(
            lambda: supabase.table("ats_website").select("id, ats_url").order("id")
        )
    except Exception as exc:
        print(f"::warning::{tag}Scrape telemetry skipped (ats_website lookup failed: {type(exc).__name__})")
        events = [_telemetry_event(obs, "lookup_failed") for obs in observations]
        _emit_telemetry_json(tag, label, 0, len(observations), 0, events)
        return 0, len(observations)

    key_to_ids: dict[tuple[str, ...], list] = {}
    for row in ats_rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        key = scrape_board_key(row.get("ats_url"))
        if key:
            key_to_ids.setdefault(key, []).append(row["id"])

    import uuid

    payload = []
    events = []
    unmapped = 0
    unmapped_statuses = Counter()
    ambiguous = 0
    for obs in observations:
        status = obs.get("status")
        if status not in VALID_SCRAPE_STATUSES:
            raise ValueError(f"Invalid scrape status {status!r}; expected one of {sorted(VALID_SCRAPE_STATUSES)}")
        key = scrape_board_key(obs.get("url"))
        matches = key_to_ids.get(key, ()) if key else ()
        if not matches:
            unmapped += 1
            unmapped_statuses[status] += 1
            events.append(_telemetry_event(obs, "unmapped"))
            continue
        if len(matches) > 1:
            ambiguous += 1
            events.append(_telemetry_event(obs, "ambiguous"))
            continue
        events.append(_telemetry_event(obs, "mapped"))
        started = obs.get("started_at") or datetime.now(timezone.utc).isoformat()
        finished = obs.get("finished_at") or started
        payload.append(
            {
                "id": str(uuid.uuid4()),
                "ats_website_id": matches[0],
                "status": status,
                "created_at": started,
                "updated_at": finished,
                "finished_at": finished,
            }
        )

    written = 0
    if payload:
        try:
            retry_call(lambda: supabase.table("scrapes").upsert(payload).execute())
            written = len(payload)
        except Exception as exc:
            print(f"::warning::{tag}Scrape telemetry upsert failed ({type(exc).__name__})")
    unmapped_detail = ""
    if unmapped_statuses:
        breakdown = ", ".join(f"{k}={v}" for k, v in sorted(unmapped_statuses.items()))
        unmapped_detail = f" ({breakdown})"
    extra = f", ambiguous={ambiguous}" if ambiguous else ""
    print(f"{tag}Scrape telemetry: logged={written}, unmapped={unmapped}{unmapped_detail}{extra}")
    _emit_telemetry_json(tag, label, written, unmapped, ambiguous, events)
    return written, unmapped


def extract_jsonld_jobposting(html: str) -> dict | None:
    """Return the first schema.org JobPosting dict from HTML (handles lists and @graph)."""
    if not html:
        return None
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop(0)
            if isinstance(item, list):
                stack.extend(item)
                continue
            if not isinstance(item, dict):
                continue
            item_type = item.get("@type")
            types = item_type if isinstance(item_type, list) else [item_type]
            if any(isinstance(t, str) and t.lower() == "jobposting" for t in types):
                return item
            graph = item.get("@graph")
            if isinstance(graph, list):
                stack.extend(graph)
    return None


def extract_jsonld_metadata(posting: dict | None) -> dict:
    """Extract optional lead-gen metadata from a schema.org JobPosting dict."""
    out = {
        "valid_through": None,
        "hiring_organization": None,
        "company_website": None,
        "salary": None,
        "industry": None,
    }
    if not isinstance(posting, dict):
        return out
    raw_valid = posting.get("validThrough")
    if raw_valid:
        iso = _ISO_DATE_RE.search(str(raw_valid))
        if iso:
            try:
                out["valid_through"] = datetime(
                    int(iso.group(1)), int(iso.group(2)), int(iso.group(3))
                ).date().isoformat()
            except ValueError:
                pass
    org = posting.get("hiringOrganization")
    if isinstance(org, dict):
        org_name = clean_text(org.get("name"))
        if org_name:
            out["hiring_organization"] = org_name
        same_as = org.get("sameAs")
        if isinstance(same_as, list):
            same_as = next((x for x in same_as if isinstance(x, str) and x.startswith(("http://", "https://"))), None)
        if isinstance(same_as, str) and same_as.startswith(("http://", "https://")):
            out["company_website"] = same_as.strip()
    salary = posting.get("baseSalary")
    if isinstance(salary, dict):
        val = salary.get("value")
        cur = clean_text(salary.get("currency"))
        if isinstance(val, dict):
            mn, mx, unit = val.get("minValue"), val.get("maxValue"), clean_text(val.get("unitText"))
            if mn is not None or mx is not None:
                rng = f"{mn}-{mx}" if mn is not None and mx is not None else str(mn if mn is not None else mx)
                out["salary"] = " ".join(p for p in (cur, rng, unit) if p)
        elif val is not None and str(val).strip():
            out["salary"] = " ".join(p for p in (cur, str(val).strip()) if p)
    ind = posting.get("industry")
    if isinstance(ind, list):
        ind = ind[0] if ind else None
    if ind and clean_text(ind):
        out["industry"] = clean_text(ind)
    return out
