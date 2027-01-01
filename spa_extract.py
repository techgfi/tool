"""Hydration-payload and public-CMS extraction for JS/SPA company websites.

Recovers founders, executives, department leads, company-domain emails,
LinkedIn URLs, and conservative headcount claims/bands without a headless
browser. All parsers are size-capped, ReDoS-safe, and crash-proof on malformed
HTML/JSON/JS. No imports from contact_enrichment; zero side effects on import.
"""

from __future__ import annotations

import html as html_lib
import ipaddress
import json
import re
import socket
import time
from typing import Any, Callable
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

import contact_matching as cm

USER_AGENT = "GFIContactEnrichment/1.0 (+https://growthforimpact.co)"
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 8
MAX_REDIRECTS = 4
MAX_HTML_CHARS = 2_000_000
MAX_SCRIPT_CHARS = 512_000
MAX_TOTAL_PAYLOAD_CHARS = 1_500_000
MAX_RESPONSE_BYTES = 512 * 1024
MAX_RSC_CHUNKS = 200
MAX_NODES_VISITED = 25_000
MAX_JSON_DEPTH = 14
MAX_DEOBF_CHARS = 8_192
MAX_PROBE_REQUESTS = 3
MAX_EVIDENCE_CHARS = 240
MAX_HEADCOUNT = 5_000_000

_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")

_VALID_BUILD_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{1,128}$")
_UNICODE_ESC_RE = re.compile(r"(?:\\\\|\\)u00([2-7][0-9a-fA-F])")
_MAILTO_RE = re.compile(r"mailto\s*:\s*([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24})", re.I)
_HONORIFIC_RE = re.compile(r"^(?:dr|prof|mr|mrs|ms|mx)\.?\s+", re.I)
_SENTENCE_VERB_RE = re.compile(
    r"\b(?:honored|honoured|named|appointed|announced|wins?|won|speaks?|speaking|"
    r"featured|interviewed|quoted|invests?|raised|launches?|launched|joins?|joined|"
    r"shares?|shared|discusses?|discussing|explains?|writes?|wrote|says?|said|"
    r"awarded|recognized|recognised|celebrates?|presents?|presented|received|"
    r"selected|shortlisted)\b",
    re.I,
)
_CHALLENGE_RE = re.compile(
    r"(?:cf-chl|cf-browser-verification|captcha|recaptcha|hcaptcha|turnstile|"
    r"verify\s+you\s+are\s+human|just\s+a\s+moment|attention\s+required)",
    re.I,
)
_CAPTCHA_KEYS = frozenset({"captcha", "challenge"})

_NEXT_ROUTES = ("about", "team", "leadership", "company", "contact")
_WP_SLUGS = "about,about-us,team,leadership,company,our-team,contact"
_WP_SKIP_SLUG_RE = re.compile(
    r"(?:privacy|terms|cookie|gdpr|dsgvo|legal|policy|disclaimer|accessibility|"
    r"career|careers|job|jobs|opening|blog|news|press|event|webinar|case-stud|"
    r"testimonial|investor|partner|faq|support|help|login|signup|cart|checkout)",
    re.I,
)
_WP_HEADCOUNT_SLUG_RE = re.compile(r"^(?:about|about-us|company|who-we-are|our-story|home)?$", re.I)
_WP_USER_BAD_TOKENS = frozenset({
    "admin", "administrator", "editor", "author", "webmaster", "support", "staff",
    "marketing", "info", "team", "root", "user", "test", "wordpress", "wp",
    "owner", "manager", "sales", "hello", "contact", "studio", "agency", "media",
    "press", "news", "editorial", "content", "seo", "digital", "noreply",
})

_EXCLUDED_CONTAINER_KEYS = frozenset({
    "investor", "investors", "backedby", "backers", "funding", "funds",
    "customer", "customers", "client", "clients", "testimonial", "testimonials",
    "review", "reviews", "quote", "quotes", "endorsement", "endorsements",
    "advisor", "advisors", "advisory", "advisoryboard", "boardofadvisors",
    "mentor", "mentors", "speaker", "speakers", "panelist", "panelists",
    "sponsor", "sponsors", "portfolio", "portfoliocompanies", "casestudy",
    "casestudies", "partner", "partners", "partnerships", "ecosystem",
    "press", "news", "media", "article", "articles", "post", "posts",
    "blog", "blogs", "author", "authors", "story", "stories", "alumni",
    "former", "past", "retired", "competitor", "competitors",
    "vendor", "vendors", "supplier", "suppliers", "comment", "comments",
})
_JOB_CONTAINER_KEYS = frozenset({
    "job", "jobs", "career", "careers", "opening", "openings",
    "openrole", "openroles", "listing", "listings", "vacancy", "vacancies",
    "jobposting", "jobpostings",
})
_FOUNDER_CONTAINER_KEYS = frozenset({
    "founder", "founders", "cofounder", "cofounders",
})
_EXCLUDED_LABEL_RE = re.compile(
    r"\b(?:investor|advisor|advisory|board\s+observer|mentor|testimonial|"
    r"customer|client|speaker|panelist|sponsor|alumni|former|past|retired|"
    r"portfolio|vc|venture|press|author|editor|contributor|featured)\b",
    re.I,
)
_BIO_EXCLUDED_START_RE = re.compile(
    r"^\s*(?:former|ex[\-\s]|retired|investor|advisor|mentor|partner\s+at|"
    r"managing\s+partner\s+at|general\s+partner\s+at)\b",
    re.I,
)

_PERSON_NAME_KEYS = ("name", "fullName", "full_name", "displayName", "display_name", "personName", "person_name")
_FIRST_NAME_KEYS = ("firstName", "first_name", "givenName", "given_name")
_LAST_NAME_KEYS = ("lastName", "last_name", "familyName", "family_name")
_TITLE_KEYS = (
    "jobTitle", "job_title", "role", "position", "designation",
    "title", "jobRole", "job_role", "occupation", "subtitle", "headline", "function",
)
_EMAIL_KEYS = (
    "email", "workEmail", "work_email", "emailAddress", "email_address",
    "contactEmail", "contact_email", "mail",
)
_LINKEDIN_KEYS = (
    "linkedin", "linkedinUrl", "linkedin_url", "linkedIn", "linkedInUrl",
    "linkedIn_url", "linkedinProfile", "linkedin_profile", "profileUrl",
    "profile_url", "sameAs", "url",
)
_SOCIAL_SUBKEYS = ("contact", "social", "socials", "socialLinks", "social_links", "links", "profiles", "meta", "acf", "fields")
_ORG_KEYS = (
    "company", "companyName", "company_name", "organization", "organisation",
    "org", "employer", "worksFor", "affiliation", "firm", "fund", "client",
)
_ORG_URL_KEYS = ("companyUrl", "company_url", "companyDomain", "company_domain", "website")
_LABEL_KEYS = ("category", "group", "kind", "memberType", "member_type", "teamType", "team_type", "badge", "tag", "tags", "type", "roleType", "role_type")
_HEADCOUNT_KEYS = frozenset({
    "employeecount", "employeescount", "headcount", "teamsize",
    "numberofemployees", "numemployees", "staffcount", "companyheadcount",
    "employeerange", "employeesrange", "companysize",
})
_COMPANY_TEXT_KEYS = frozenset({
    "description", "about", "summary", "mission", "overview", "intro",
    "hero", "tagline", "subheadline", "copy", "body", "excerpt",
    "content", "text", "paragraph", "richtext", "markdown", "stats", "metrics", "facts",
})
_SKIP_WALK_KEYS = frozenset({
    "runtimeconfig", "publicruntimeconfig", "serverruntimeconfig",
    "buildmanifest", "css", "styles", "chunks", "fontmanifest",
    "translations", "i18n", "messages", "locales", "theme", "icons",
    "images", "assets", "scripts", "webpack", "sentry", "analytics",
    "gtm", "ga", "cookies", "consent", "privacy", "terms", "legal",
    "navigation", "navbar", "menus", "breadcrumbs",
})

_OWN_TOKEN_STOPWORDS = frozenset({
    "the", "and", "for", "inc", "ltd", "llc", "gmbh", "corp", "corporation",
    "company", "group", "holdings", "global", "international", "labs", "tech",
    "technologies", "solutions", "services", "systems", "pvt", "private",
    "limited", "plc", "sas", "sarl", "bv", "nv", "ab", "as", "ag", "oy",
    "www", "com", "org", "net", "app", "get", "hq",
})
_ALLOWED_TITLE_ORG_WORDS = frozenset({
    "engineering", "software", "hardware", "product", "design", "ux", "ui",
    "data", "analytics", "ai", "ml", "machine", "learning", "research", "science",
    "technology", "tech", "it", "information", "security", "cybersecurity",
    "cloud", "platform", "infrastructure", "devops", "sre", "mobile", "web",
    "frontend", "backend", "fullstack", "systems", "embedded", "robotics",
    "electrical", "mechanical", "civil", "structural", "chemical", "industrial",
    "operations", "ops", "business", "corporate", "strategy", "growth",
    "marketing", "brand", "content", "communications", "comms", "pr", "digital",
    "sales", "revenue", "commercial", "partnerships", "channel", "enterprise",
    "account", "accounts", "customer", "customers", "client", "clients",
    "success", "support", "service", "services", "experience", "finance",
    "financial", "accounting", "tax", "treasury", "legal", "compliance",
    "privacy", "policy", "risk", "audit", "procurement", "purchasing", "supply",
    "chain", "logistics", "manufacturing", "production", "quality", "ehs", "hse",
    "hseq", "safety", "health", "environment", "environmental", "sustainability",
    "esg", "impact", "climate", "energy", "solar", "wind", "grid", "power",
    "battery", "hydrogen", "carbon", "water", "projects", "project", "program",
    "programme", "delivery", "implementation", "consulting", "advisory",
    "people", "talent", "hr", "human", "resources", "recruitment", "recruiting",
    "culture", "office", "administration", "admin", "emea", "apac", "latam",
    "europe", "americas", "asia", "africa", "north", "south", "east", "west",
    "global", "international", "regional", "national", "india", "germany", "uk",
    "us", "usa", "france", "sweden", "norway", "finland", "denmark", "nordics",
    "dach", "benelux", "middle", "china", "japan", "australia", "canada",
    "singapore", "the", "and", "of", "for", "development", "innovation",
    "transformation", "solutions", "insights", "payments", "billing",
    "credit", "underwriting", "clinical", "medical", "regulatory",
    "affairs", "education", "training", "community", "events", "field", "site",
    "plant", "fleet", "network", "firmware", "architecture", "qa",
    "testing", "automation", "modeling", "modelling", "core",
    "new", "market", "markets", "strategic", "special", "technical", "general",
    "staff", "chief", "executive", "senior", "managing", "deputy", "head",
    "director", "vp", "officer", "founder", "founding",
})
_FOREIGN_ENTITY_SUFFIX_RE = re.compile(
    r"\b(?:inc|ltd|llc|llp|gmbh|ag|ab|oy|bv|nv|sas|sarl|plc|corp|corporation|"
    r"capital|ventures|partners|group|holdings|properties|bank|foundation|"
    r"university|institute|fund|management)\b",
    re.I,
)
_ROLE_PRIORITY = {
    "founder": 5,
    "exec": 4,
    "dept_head": 3,
    "hiring_manager": 2,
    "recruiter": 1,
    "hr": 1,
    "other": 0,
}

_EMP_NOUNS = (
    r"(?:employees|team members|people|professionals|staff|colleagues|engineers|experts|"
    r"mitarbeiter(?:innen|n)?|besch[aä]ftigte(?:n)?|anst[aä]llda|medarbetare|ansatte|"
    r"salari[eé]s?|collaborateurs?|employ[eé]s?|ty[oö]ntekij[aä]{1,2}|medewerkers)"
)
_COUNT = r"([1-9]\d{0,2}(?:,\d{3}){1,2}|[1-9]\d{0,6})(?![\w+]|[.,]\d)"
_HEADCOUNT_PATTERNS = (
    re.compile(
        r"\b(?:we are|we're|our team (?:has|is|includes|consists of)|team of|"
        r"company of|workforce of|staff of|approx(?:\.|imately)?|"
        r"around|roughly|about|employs?|employing|with)\s+"
        + _COUNT + r"\s+" + _EMP_NOUNS + r"\b",
        re.I,
    ),
    re.compile(
        r"\b(?:number of employees|company size|headcount|team size|employees)\s*[:–—-]\s*"
        + _COUNT + r"(?!\s*(?:[-–—]|to)\s*\d)",
        re.I,
    ),
    re.compile(
        r"\b" + _COUNT + r"\s+(?:employees|team members|full[\s\-]time employees|ftes|"
        r"mitarbeiter(?:innen|n)?|besch[aä]ftigte(?:n)?|anst[aä]llda|medarbetare|ansatte|"
        r"salari[eé]s?|collaborateurs?|employ[eé]s?|ty[oö]ntekij[aä]{1,2}|medewerkers)\b",
        re.I,
    ),
)
_HEADCOUNT_PREV_REJECT_RE = re.compile(
    r"(?:founded|established|since|serving|served|trusted by|helping|helped|"
    r"trained|supported|reached|joined by|over|more than|up to|at least|between|"
    r"fewer than|less than|under|below|no more than|not more than|at most|nearly|almost|"
    r"portfolio of|backed by|customers?|clients?|users?|members?|patients?|"
    r"students?|subscribers?|followers?|partners?|downloads?|projects?|"
    r"reviews?|locations?|countries|offices?|cities|years?|million|billion|"
    r"usd|eur|gbp|sek|nok|inr|\$|€|£|previously|formerly|earlier|prior|"
    r"\d\s*(?:[-–—]|to|and))\s*$",
    re.I,
)
_SIZE_CEILING_STRICT_RE = re.compile(
    r"\b(?:fewer\s+than|less\s+than|under|below)\s+"
    + _COUNT + r"\s+(?:employees|team members|people|professionals|staff|full[\s\-]time employees|ftes)\b",
    re.I,
)
_SIZE_CEILING_INCL_RE = re.compile(
    r"\b(?:no\s+more\s+than|not\s+more\s+than|at\s+most|up\s+to)\s+"
    + _COUNT + r"\s+(?:employees|team members|people|professionals|staff|full[\s\-]time employees|ftes)\b",
    re.I,
)
_HEADCOUNT_NEXT_REJECT_RE = re.compile(
    r"^\s*(?:clients?|customers?|users?|members?|patients?|students?|subscribers?|"
    r"followers?|partners?|projects?|locations?|countries|offices?|cities|"
    r"years?|months?|weeks?|days?|hours?|percent|%|mw|gw|kw|kg|ton|tons|"
    r"tons|tonnes|kwh|mwh|gwh|co2|million|billion|thousand|usd|eur|gbp|"
    r"in\s+(?:our|the|20\d\d)|on\s+(?:our|the)|at\s+our|by\s+20\d\d|or\s+more|\+)",
    re.I,
)
_STRICT_SIZE_BAND_RE = re.compile(
    r"\b(?:company size|number of employees|company headcount|team size)\s*[:–—-]\s*"
    + _COUNT + r"\s*(?:[-–—]|to)\s*" + _COUNT + r"(?!\s*\+)",
    re.I,
)
_SIZE_FLOOR_RE = re.compile(
    r"\b(?:we (?:employ|have|are)|our (?:company|team) (?:has|employs)|company size:)\s+"
    r"(?:(?:more than|at least|over)\s+([\d,]{1,9})|([\d,]{1,9})\s*\+)"
    r"\s+(?:employees|people|team members|professionals)\b",
    re.I,
)
_DIRECT_RANGE_RE = re.compile(r"^\s*" + _COUNT + r"\s*(?:[-–—]|to)\s*" + _COUNT + r"\s*(?:employees|people)?\s*$", re.I)
_DIRECT_FLOOR_RE = re.compile(
    r"^\s*(?:(?:more than|at least|over|>\s*|≥\s*)([\d,]{1,9})|([\d,]{1,9})\s*\+)\s*(?:employees|people)?\s*$",
    re.I,
)
_SITE_ROLE_PHRASE = (
    r"(?:co[\s\-]?founder(?:\s*(?:&|and|/)\s*(?:ceo|cto|coo|cfo|cpo|cmo))?|"
    r"founder(?:\s*(?:&|and|/)\s*(?:ceo|cto|coo|cfo|cpo|cmo))?|"
    r"chief\s+(?:executive|technology|operating|financial|product|marketing|sustainability|climate|impact|science|engineering|revenue|commercial|ai|digital|strategy|legal)\s+officer|"
    r"ceo|cto|coo|cfo|cso|managing\s+director|gesch[aä]ftsf[uü]hrer(?:in)?|"
    r"(?:head|director|vp|vice\s+president)\s+of\s+[A-Za-z][A-Za-z &/\-]{2,40}|"
    r"[A-Za-z][A-Za-z &/\-]{2,25}\s+manager)"
)
_INLINE_ROLE_NAME_RE = re.compile(
    rf"^({_SITE_ROLE_PHRASE})\s*[:–—-]\s*(.+)$",
    re.I,
)
_INLINE_NAME_PAREN_ROLE_RE = re.compile(r"^(.{5,50}?)\s*\(([^()]{2,60})\)\s*$")
_CARD_FOOTER_REJECT_RE = re.compile(r"(?:©|copyright|all rights reserved|privacy policy|cookie policy|terms of service)", re.I)
_EXCLUDED_SECTION_RE = re.compile(
    r"\b(?:our\s+)?(?:investors?|backed\s+by|customers?|clients?|testimonials?|"
    r"advisors?|advisory\s+board|board\s+of\s+advisors|mentors?|speakers?|"
    r"sponsors?|partners?|case\s+studies|reviews?|press)\b",
    re.I,
)


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key or "").lower())


def _timed_out(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _truncate_evidence(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = re.sub(r"\s+", " ", str(text)).strip()
    if not cleaned:
        return None
    return cleaned[:MAX_EVIDENCE_CHARS]


def _company_brand_tokens(company_name: str = "", domain: str = "") -> set[str]:
    tokens: set[str] = set()
    bl = re.sub(r"[^a-z0-9]", "", cm._brand_label(domain).lower())
    if len(bl) >= 3:
        tokens.add(bl)
    for w in re.split(r"[^a-z0-9]+", f"{company_name or ''} {cm._brand_label(domain)}".lower()):
        if len(w) >= 3 and w not in _OWN_TOKEN_STOPWORDS:
            tokens.add(w)
    return tokens


def _is_excluded_role_title(title: str) -> bool:
    return cm.role_category(title) in {"hr", "recruiter"} or bool(cm._JD_RECRUITER_RE.search(title or ""))


def _role_kind(title: str) -> str:
    cat = cm.role_category(title)
    if cat == "dept_head":
        return "dept_lead"
    return cat


def _dept_hint(title: str) -> str | None:
    dept = cm.job_department({"title": title})
    return str(dept) if dept else None


def _clean_title(raw_title: Any) -> str:
    if isinstance(raw_title, dict) and "rendered" in raw_title:
        raw_title = raw_title.get("rendered")
    if not isinstance(raw_title, str):
        return ""
    t = html_lib.unescape(raw_title) if "&" in raw_title else raw_title
    if "<" in t and ">" in t:
        t = BeautifulSoup(t, "html.parser").get_text(" ")
    t = re.sub(r"^[^\w(]+", "", t.strip())
    t = re.sub(r"[^\w.)]+$", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\bCo\s*-\s*founder\b", "Co-Founder", t, flags=re.I)
    if not t or len(t) > 75 or "@" in t or "http://" in t.lower() or "https://" in t.lower():
        return ""
    if t.isdigit():
        return ""
    if t.endswith(".") and not re.search(r"\b(?:inc|ltd|jr|sr)\.$", t, re.I):
        return ""
    if _SENTENCE_VERB_RE.search(t):
        return ""
    return t


def _clean_name(raw_name: Any, brand_tokens: set[str] | tuple[str, ...] = ()) -> str:
    if isinstance(raw_name, dict) and "rendered" in raw_name:
        raw_name = raw_name.get("rendered")
    if not isinstance(raw_name, str):
        return ""
    txt = html_lib.unescape(raw_name) if "&" in raw_name else raw_name
    if "<" in txt and ">" in txt:
        txt = BeautifulSoup(txt, "html.parser").get_text(" ")
    name = re.sub(r"\s+", " ", txt).strip(" .,;:|—–-")
    name = _HONORIFIC_RE.sub("", name).strip(" .,;:|—–-")
    if cm._looks_like_person_name(name, brand_tokens=brand_tokens):
        return name
    return ""


def _matches_own_phrase(phrase: str, own_tokens: set[str]) -> bool:
    if not own_tokens:
        return False
    words = [w for w in re.split(r"[^a-z0-9]+", phrase.lower()) if len(w) >= 3]
    compact = re.sub(r"[^a-z0-9]", "", phrase.lower())
    return any(w in own_tokens for w in words) or any(tok in compact for tok in own_tokens if len(tok) >= 4)


def _is_foreign_company_title(title: str, company_name: str = "", domain: str = "") -> bool:
    t = str(title or "").strip()
    if not t:
        return False
    if cm._EXCLUDED_ROLE_RE.search(t):
        return True
    own_tokens = _company_brand_tokens(company_name, domain)

    def _is_foreign_phrase(phrase: str) -> bool:
        p = phrase.strip(" ,;:|—–-()")
        if not p or _matches_own_phrase(p, own_tokens):
            return False
        words = [w for w in re.split(r"[^a-z0-9&]+", p.lower()) if w]
        if not words or all(w in _ALLOWED_TITLE_ORG_WORDS for w in words):
            return False
        return True

    m_poss = re.match(r"^([A-Z][A-Za-z0-9&\-]+)['’]s\s+", t)
    if m_poss and _is_foreign_phrase(m_poss.group(1)):
        return True

    for m in re.finditer(
        r"\b(?:at|for)\s+([A-Z0-9][A-Za-z0-9&'\.\-]*(?:\s+[A-Z0-9][A-Za-z0-9&'\.\-]*){0,4})",
        t,
    ):
        if _is_foreign_phrase(m.group(1)):
            return True

    for m in re.finditer(
        r"\b(?:co[\s\-]?founder|founder|ceo|chief\s+executive(?:\s+officer)?|"
        r"managing\s+director|president|director|vp)\s+of\s+"
        r"([A-Z0-9][A-Za-z0-9&'\.\-]*(?:\s+[A-Z0-9][A-Za-z0-9&'\.\-]*){0,4})",
        t,
        re.I,
    ):
        if _is_foreign_phrase(m.group(1)):
            return True

    parts = [p.strip() for p in re.split(r"[,|]", t) if p.strip()]
    if len(parts) >= 2:
        for seg in parts[1:]:
            if cm.role_category(seg) != "other":
                continue
            if _is_foreign_phrase(seg):
                return True

    m_ent = re.search(
        r"\b(?:vp|ceo|founder|co[\s\-]?founder|md|director)\s+"
        r"([A-Z][A-Za-z0-9&\-]+(?:\s+[A-Za-z0-9&\-]+){1,3})",
        t,
        re.I,
    )
    if m_ent and _FOREIGN_ENTITY_SUFFIX_RE.search(m_ent.group(1)):
        if not _matches_own_phrase(m_ent.group(1), own_tokens):
            return True
    return False


def _domain_from_url_or_host(raw: str) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if "://" in val:
        try:
            return cm._host_without_www(urlparse(val).hostname or "")
        except ValueError:
            return ""
    if val.startswith("//"):
        try:
            return cm._host_without_www(urlparse("https:" + val).hostname or "")
        except ValueError:
            return ""
    if "." in val and " " not in val and "/" not in val:
        return cm._host_without_www(val)
    return ""


_SOCIAL_HOSTS = (
    "linkedin.com", "twitter.com", "x.com", "github.com", "gitlab.com",
    "youtube.com", "youtu.be", "instagram.com", "facebook.com", "medium.com",
    "substack.com", "wellfound.com", "angellist.com", "crunchbase.com",
)


def _is_social_host(host: str) -> bool:
    h = cm._host_without_www(host)
    return any(h == s or h.endswith("." + s) for s in _SOCIAL_HOSTS)


def _is_foreign_org_field(obj: dict[str, Any], company_name: str = "", domain: str = "") -> bool:
    if not domain and not company_name:
        return False
    own_tokens = _company_brand_tokens(company_name, domain)

    for key in _ORG_KEYS:
        if key not in obj or obj[key] is None:
            continue
        entries = obj[key] if isinstance(obj[key], list) else [obj[key]]
        saw_value = False
        matched_own = False
        for entry in entries:
            if isinstance(entry, dict):
                e_url = entry.get("url") or entry.get("website") or entry.get("domain") or ""
                e_host = _domain_from_url_or_host(str(e_url))
                if e_host and not _is_social_host(e_host):
                    saw_value = True
                    if domain and cm._is_same_or_subdomain(e_host, domain):
                        matched_own = True
                        continue
                e_name = entry.get("name") or entry.get("legalName") or ""
                if isinstance(e_name, str) and e_name.strip():
                    saw_value = True
                    if _matches_own_phrase(e_name, own_tokens):
                        matched_own = True
            elif isinstance(entry, str) and entry.strip():
                val = entry.strip()
                e_host = _domain_from_url_or_host(val)
                if e_host and not _is_social_host(e_host):
                    saw_value = True
                    if domain and cm._is_same_or_subdomain(e_host, domain):
                        matched_own = True
                else:
                    saw_value = True
                    if _matches_own_phrase(val, own_tokens):
                        matched_own = True
        if saw_value and not matched_own:
            return True

    for key in _ORG_URL_KEYS:
        raw = obj.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        host = _domain_from_url_or_host(raw)
        if host and not _is_social_host(host) and domain and not cm._is_same_or_subdomain(host, domain):
            return True
    return False


def _has_excluded_label(obj: dict[str, Any]) -> bool:
    for key in _LABEL_KEYS:
        val = obj.get(key)
        if val is None:
            continue
        items = val if isinstance(val, list) else [val]
        for item in items:
            txt = item.get("name") if isinstance(item, dict) else item
            if isinstance(txt, str) and txt.strip() and _EXCLUDED_LABEL_RE.search(txt):
                return True
    return False


def _deobfuscate_text(raw: str) -> str:
    if not raw:
        return ""
    s = str(raw)
    if len(s) > MAX_DEOBF_CHARS:
        s = s[:MAX_DEOBF_CHARS]
    if "\\u00" in s.lower():
        s = _UNICODE_ESC_RE.sub(lambda m: chr(int(m.group(1), 16)), s)
    if "\\/" in s:
        s = s.replace("\\/", "/")
    if "&" in s and (";" in s):
        s = html_lib.unescape(s)
    if "%40" in s.lower() or "%3a" in s.lower() or "%2e" in s.lower():
        s = re.sub(r"%40", "@", s, flags=re.I)
        s = re.sub(r"%2e", ".", s, flags=re.I)
        s = re.sub(r"%3a", ":", s, flags=re.I)
    lines = [cm._deobfuscate_line(ln) for ln in s.splitlines()[:200] if ln.strip()]
    return "\n".join(lines)


def _extract_emails_from_text(raw: str, domain: str = "", *, allow_generic: bool = True) -> list[str]:
    if not raw:
        return []
    text = _deobfuscate_text(raw)
    found: list[str] = []
    seen: set[str] = set()
    candidates = _MAILTO_RE.findall(text) + cm._EMAIL_RE.findall(text)
    for cand in candidates:
        em = cm._clean_email(cand)
        if not em or em in seen or cm.is_boilerplate_email(em):
            continue
        if not allow_generic and cm.is_generic_email(em):
            continue
        host = em.partition("@")[2]
        if host in cm._FREEMAIL_DOMAINS:
            continue
        if domain and not cm._matches_company_email_domain(host, domain):
            continue
        seen.add(em)
        found.append(em)
    return found


def _extract_linkedin_from_value(val: Any) -> tuple[list[str], list[str]]:
    """Return (person_in_urls, company_urls) found in a JSON scalar/list/dict."""
    person_urls: list[str] = []
    company_urls: list[str] = []

    def _add(raw_url: str) -> None:
        if not isinstance(raw_url, str):
            return
        u = raw_url.replace("\\/", "/").strip()
        if u.startswith("//"):
            u = "https:" + u
        if "linkedin.com" not in u.lower():
            return
        cleaned = cm._clean_linkedin(u)
        if not cleaned:
            for m in cm._LINKEDIN_IN_RE.findall(u) + cm._LINKEDIN_COMPANY_RE.findall(u):
                c2 = cm._clean_linkedin(m)
                if c2:
                    if "/in/" in c2 and c2 not in person_urls:
                        person_urls.append(c2)
                    elif "/company/" in c2 and c2 not in company_urls:
                        company_urls.append(c2)
            return
        if "/in/" in cleaned and cleaned not in person_urls:
            person_urls.append(cleaned)
        elif "/company/" in cleaned and cleaned not in company_urls:
            company_urls.append(cleaned)

    if isinstance(val, str):
        _add(val)
    elif isinstance(val, list):
        for item in val[:16]:
            if isinstance(item, str):
                _add(item)
            elif isinstance(item, dict):
                for k in ("url", "href", "link", "value", "linkedin", "linkedinUrl"):
                    if isinstance(item.get(k), str):
                        _add(item[k])
    elif isinstance(val, dict):
        for k in ("url", "href", "link", "value", "linkedin", "linkedinUrl", "linkedin_url"):
            if isinstance(val.get(k), str):
                _add(val[k])
    return person_urls, company_urls


def _parse_int_count(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    if isinstance(raw, int):
        return raw if 1 <= raw <= MAX_HEADCOUNT else None
    match = re.fullmatch(_COUNT, str(raw or "").strip())
    if match:
        val = int(match.group(1).replace(",", ""))
        if 1 <= val <= MAX_HEADCOUNT:
            return val
    return None


def _parse_headcount_value(val: Any) -> tuple[set[int], set[tuple[int, int]]]:
    counts: set[int] = set()
    bands: set[tuple[int, int]] = set()
    if isinstance(val, bool) or val is None:
        return counts, bands
    if isinstance(val, (int, float)):
        c = _parse_int_count(val)
        if c:
            counts.add(c)
        return counts, bands
    if isinstance(val, dict):
        if val.get("value") is not None:
            c = _parse_int_count(val["value"])
            if c:
                counts.add(c)
                return counts, bands
        lo = _parse_int_count(val.get("minValue") if "minValue" in val else val.get("min"))
        hi = _parse_int_count(val.get("maxValue") if "maxValue" in val else val.get("max"))
        if lo and hi:
            if lo == hi:
                counts.add(lo)
            elif lo < hi:
                bands.add((lo, hi))
        return counts, bands
    if isinstance(val, str):
        txt = val.strip()
        c = _parse_int_count(txt)
        if c:
            counts.add(c)
            return counts, bands
        m_rng = _DIRECT_RANGE_RE.fullmatch(txt)
        if m_rng:
            lo, hi = _parse_int_count(m_rng.group(1)), _parse_int_count(m_rng.group(2))
            if lo and hi:
                if lo == hi:
                    counts.add(lo)
                elif lo < hi:
                    bands.add((lo, hi))
            return counts, bands
        m_flr = _DIRECT_FLOOR_RE.fullmatch(txt)
        if m_flr:
            lo = _parse_int_count(m_flr.group(1) or m_flr.group(2))
            if lo and lo < MAX_HEADCOUNT:
                bands.add((lo, MAX_HEADCOUNT))
    return counts, bands


def _extract_headcount_text(text: str) -> tuple[set[int], set[tuple[int, int]]]:
    counts: set[int] = set()
    bands: set[tuple[int, int]] = set()
    if not text or len(text) < 6:
        return counts, bands
    norm = re.sub(r"\s+", " ", text[:16_000])
    for pat in _HEADCOUNT_PATTERNS:
        for m in pat.finditer(norm):
            before = norm[max(0, m.start() - 60):m.start()]
            after = norm[m.end():m.end() + 60]
            if _HEADCOUNT_PREV_REJECT_RE.search(before) or _HEADCOUNT_NEXT_REJECT_RE.search(after):
                continue
            c = _parse_int_count(m.group(1))
            if c:
                counts.add(c)
    for pat in (_STRICT_SIZE_BAND_RE, _SIZE_FLOOR_RE, _SIZE_CEILING_STRICT_RE, _SIZE_CEILING_INCL_RE):
        for m in pat.finditer(norm):
            before = norm[max(0, m.start() - 60):m.start()]
            after = norm[m.end():m.end() + 60]
            if _HEADCOUNT_PREV_REJECT_RE.search(before):
                continue
            if pat is _STRICT_SIZE_BAND_RE:
                lo, hi = _parse_int_count(m.group(1)), _parse_int_count(m.group(2))
            elif pat is _SIZE_FLOOR_RE:
                lo, hi = _parse_int_count(m.group(1) or m.group(2)), MAX_HEADCOUNT
            elif pat is _SIZE_CEILING_STRICT_RE:
                if _HEADCOUNT_NEXT_REJECT_RE.search(after):
                    continue
                upper = _parse_int_count(m.group(1))
                lo, hi = (1, upper - 1) if upper and upper >= 2 else (None, None)
            else:
                if _HEADCOUNT_NEXT_REJECT_RE.search(after):
                    continue
                upper = _parse_int_count(m.group(1))
                lo, hi = (1, upper) if upper else (None, None)
            if lo and hi and lo <= hi:
                bands.add((lo, hi))
    return counts, bands


def _extract_balanced(text: str, start: int, open_ch: str, close_ch: str, limit: int = MAX_SCRIPT_CHARS) -> tuple[str | None, int]:
    """O(n) balanced delimiter extractor respecting JS/JSON string escapes."""
    n = min(len(text), start + limit)
    if start >= n or text[start] != open_ch:
        return None, start
    depth = 0
    in_str: str | None = None
    escaped = False
    i = start
    while i < n:
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
        else:
            if ch in ('"', "'"):
                in_str = ch
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return text[start:i + 1], i + 1
        i += 1
    return None, n


def _loads_json_safe(raw: str) -> Any:
    if not raw or len(raw) > MAX_SCRIPT_CHARS:
        return None
    try:
        return json.loads(raw, strict=False)
    except Exception:
        return None


def _parse_js_literal(raw: str, env: dict[str, Any] | None = None) -> Any:
    """Safely parse a JSON-like JS object/array literal without eval().

    Supports double/single-quoted strings, unquoted identifier keys, undefined,
    void 0, simple parameter substitution for Nuxt IIFEs, and trailing commas.
    """
    if not raw or len(raw) > MAX_SCRIPT_CHARS:
        return None
    fast = _loads_json_safe(raw)
    if fast is not None:
        return fast

    n = len(raw)
    i = 0
    nodes = 0

    def _skip_ws() -> None:
        nonlocal i
        while i < n:
            ch = raw[i]
            if ch in " \t\r\n":
                i += 1
            elif ch == "/" and i + 1 < n and raw[i + 1] == "/":
                i += 2
                while i < n and raw[i] != "\n":
                    i += 1
            elif ch == "/" and i + 1 < n and raw[i + 1] == "*":
                end = raw.find("*/", i + 2)
                i = n if end == -1 else end + 2
            else:
                break

    def _read_string() -> str:
        nonlocal i
        quote = raw[i]
        i += 1
        out: list[str] = []
        while i < n:
            ch = raw[i]
            i += 1
            if ch == "\\":
                if i >= n:
                    break
                esc = raw[i]
                i += 1
                if esc == "n":
                    out.append("\n")
                elif esc == "r":
                    out.append("\r")
                elif esc == "t":
                    out.append("\t")
                elif esc == "u" and i + 4 <= n:
                    hex_part = raw[i:i + 4]
                    try:
                        out.append(chr(int(hex_part, 16)))
                        i += 4
                    except ValueError:
                        out.append("u")
                elif esc == "x" and i + 2 <= n:
                    hex_part = raw[i:i + 2]
                    try:
                        out.append(chr(int(hex_part, 16)))
                        i += 2
                    except ValueError:
                        out.append("x")
                else:
                    out.append(esc)
            elif ch == quote:
                return "".join(out)
            else:
                out.append(ch)
        raise ValueError("unterminated string")

    def _read_ident() -> str:
        nonlocal i
        start = i
        while i < n and (raw[i].isalnum() or raw[i] in "_$"):
            i += 1
        return raw[start:i]

    def _read_value(depth: int) -> Any:
        nonlocal i, nodes
        nodes += 1
        if depth > MAX_JSON_DEPTH or nodes > MAX_NODES_VISITED:
            raise ValueError("limit exceeded")
        _skip_ws()
        if i >= n:
            raise ValueError("unexpected eof")
        ch = raw[i]
        if ch == "{":
            i += 1
            obj: dict[str, Any] = {}
            while True:
                _skip_ws()
                if i >= n:
                    raise ValueError("unterminated object")
                if raw[i] == "}":
                    i += 1
                    return obj
                if raw[i] in ('"', "'"):
                    key = _read_string()
                else:
                    key = _read_ident()
                    if not key:
                        raise ValueError("bad key")
                _skip_ws()
                if i >= n or raw[i] != ":":
                    raise ValueError("expected colon")
                i += 1
                obj[key] = _read_value(depth + 1)
                _skip_ws()
                if i < n and raw[i] == ",":
                    i += 1
                    continue
                if i < n and raw[i] == "}":
                    i += 1
                    return obj
                raise ValueError("expected comma or }")
        if ch == "[":
            i += 1
            arr: list[Any] = []
            while True:
                _skip_ws()
                if i >= n:
                    raise ValueError("unterminated array")
                if raw[i] == "]":
                    i += 1
                    return arr
                arr.append(_read_value(depth + 1))
                _skip_ws()
                if i < n and raw[i] == ",":
                    i += 1
                    continue
                if i < n and raw[i] == "]":
                    i += 1
                    return arr
                raise ValueError("expected comma or ]")
        if ch in ('"', "'"):
            return _read_string()
        if ch in "-0123456789":
            start = i
            if raw[i] == "-":
                i += 1
            while i < n and raw[i].isdigit():
                i += 1
            is_float = False
            if i < n and raw[i] == ".":
                is_float = True
                i += 1
                while i < n and raw[i].isdigit():
                    i += 1
            if i < n and raw[i] in "eE":
                is_float = True
                i += 1
                if i < n and raw[i] in "+-":
                    i += 1
                while i < n and raw[i].isdigit():
                    i += 1
            num_txt = raw[start:i]
            return float(num_txt) if is_float else int(num_txt)
        ident = _read_ident()
        if ident == "true":
            return True
        if ident == "false":
            return False
        if ident in ("null", "undefined", "NaN", "Infinity"):
            return None
        if ident == "void":
            _skip_ws()
            if i < n and raw[i].isdigit():
                while i < n and raw[i].isdigit():
                    i += 1
            return None
        if env and ident in env:
            return env[ident]
        if ident:
            # Skip simple wrapper calls like new Date(...)
            _skip_ws()
            if ident == "new":
                _ = _read_ident()
                _skip_ws()
            if i < n and raw[i] == "(":
                _, end = _extract_balanced(raw, i, "(", ")", limit=2048)
                i = end
            return None
        raise ValueError("unexpected token")

    try:
        return _read_value(0)
    except Exception:
        return None


def _decode_nuxt_devalue(arr: Any) -> Any:
    """Safely expand Nuxt 3 devalue flat-array serialization (cycle/depth capped)."""
    if not isinstance(arr, list) or not arr:
        return arr
    n = len(arr)
    visited = 0
    _special_tags = {"Reactive", "ShallowReactive", "Ref", "ShallowRef", "NuxtError", "NullProtoObject"}

    def _resolve(idx: Any, depth: int, stack: set[int]) -> Any:
        nonlocal visited
        visited += 1
        if visited > MAX_NODES_VISITED or depth > MAX_JSON_DEPTH:
            return None
        if not isinstance(idx, int) or idx < 0 or idx >= n:
            return None
        if idx in stack:
            return None
        val = arr[idx]
        if isinstance(val, (str, bool)) or val is None or isinstance(val, (int, float)):
            return val
        stack.add(idx)
        try:
            if isinstance(val, list):
                if len(val) == 2 and isinstance(val[0], str) and val[0] in _special_tags and isinstance(val[1], int):
                    return _resolve(val[1], depth + 1, stack)
                if len(val) >= 1 and isinstance(val[0], str) and val[0] in {"Set", "Map", "Date", "URL", "RegExp", "BigInt"}:
                    if val[0] == "Set":
                        return [_resolve(v, depth + 1, stack) for v in val[1:200] if isinstance(v, int)]
                    if val[0] == "Map":
                        out_map: dict[str, Any] = {}
                        for j in range(1, min(len(val) - 1, 200), 2):
                            k = _resolve(val[j], depth + 1, stack)
                            if isinstance(k, str):
                                out_map[k] = _resolve(val[j + 1], depth + 1, stack)
                        return out_map
                    if val[0] in {"Date", "URL", "RegExp", "BigInt"} and len(val) == 2:
                        return val[1]
                    return None
                return [_resolve(item, depth + 1, stack) for item in val[:500] if isinstance(item, int)]
            if isinstance(val, dict):
                return {str(k): _resolve(v, depth + 1, stack) for k, v in list(val.items())[:200]}
            return None
        finally:
            stack.discard(idx)

    # Reject normal non-devalue JSON arrays whose dict values are plain strings/lists.
    sample = arr[0]
    looks_devalue = (
        isinstance(sample, list)
        and len(sample) == 2
        and isinstance(sample[0], str)
        and sample[0] in _special_tags
        and isinstance(sample[1], int)
    ) or (
        isinstance(sample, dict)
        and bool(sample)
        and all(isinstance(v, int) and -7 <= v < n for v in sample.values())
    )
    if not looks_devalue:
        return arr
    return _resolve(0, 0, set())


def _parse_nuxt_iife(script_text: str) -> Any:
    marker = "window.__NUXT__"
    idx = script_text.find(marker)
    if idx == -1:
        return None
    eq = script_text.find("=", idx + len(marker))
    if eq == -1:
        return None
    rest = script_text[eq + 1:].lstrip()
    if rest.startswith("{"):
        blob, _ = _extract_balanced(rest, 0, "{", "}")
        return _parse_js_literal(blob) if blob else None
    if rest.startswith("(function(") or rest.startswith("function("):
        paren_start = rest.find("(", rest.find("function"))
        params_raw, after_params = _extract_balanced(rest, paren_start, "(", ")", limit=4096)
        if not params_raw:
            return None
        params = [p.strip() for p in params_raw[1:-1].split(",") if p.strip()]
        body_start = rest.find("{", after_params)
        body_raw, after_body = _extract_balanced(rest, body_start, "{", "}")
        if not body_raw:
            return None
        args_start = rest.find("(", after_body)
        env: dict[str, Any] = {}
        if args_start != -1 and args_start - after_body <= 10:
            args_raw, _ = _extract_balanced(rest, args_start, "(", ")", limit=MAX_SCRIPT_CHARS)
            if args_raw:
                parsed_args = _parse_js_literal("[" + args_raw[1:-1] + "]")
                if isinstance(parsed_args, list):
                    for pname, pval in zip(params, parsed_args):
                        env[pname] = pval
        ret_idx = body_raw.find("return")
        if ret_idx == -1:
            return None
        obj_start = body_raw.find("{", ret_idx)
        if obj_start == -1:
            return None
        obj_raw, _ = _extract_balanced(body_raw, obj_start, "{", "}")
        return _parse_js_literal(obj_raw, env=env) if obj_raw else None
    return None


def _unwrap_astro_value(val: Any, depth: int = 0) -> Any:
    """Unwrap Astro island typed tuples ([0, val], [1, [...]], [4, map], etc.)."""
    if depth > MAX_JSON_DEPTH:
        return None
    if isinstance(val, list) and len(val) == 2 and isinstance(val[0], int) and val[0] in range(8):
        tag, inner = val
        if tag == 0:
            if isinstance(inner, dict):
                return {str(k): _unwrap_astro_value(v, depth + 1) for k, v in inner.items()}
            return inner
        if tag == 1 and isinstance(inner, list):
            return [_unwrap_astro_value(item, depth + 1) for item in inner[:500]]
        if tag == 4 and isinstance(inner, list):
            out: dict[str, Any] = {}
            for pair in inner[:200]:
                if isinstance(pair, list) and len(pair) == 2:
                    k = _unwrap_astro_value(pair[0], depth + 1)
                    if isinstance(k, str):
                        out[k] = _unwrap_astro_value(pair[1], depth + 1)
            return out
        if tag == 5 and isinstance(inner, list):
            return [_unwrap_astro_value(item, depth + 1) for item in inner[:200]]
        return inner if isinstance(inner, (str, int, float, bool)) else None
    if isinstance(val, dict):
        return {str(k): _unwrap_astro_value(v, depth + 1) for k, v in val.items()}
    if isinstance(val, list):
        return [_unwrap_astro_value(item, depth + 1) for item in val[:500]]
    return val


def _extract_assigned_values(script_text: str, markers: tuple[str, ...]) -> list[Any]:
    out: list[Any] = []
    for marker in markers:
        pos = 0
        while pos < len(script_text):
            idx = script_text.find(marker, pos)
            if idx == -1:
                break
            eq = script_text.find("=", idx + len(marker))
            if eq == -1 or eq - (idx + len(marker)) > 48:
                pos = idx + len(marker)
                continue
            rest = script_text[eq + 1:].lstrip()
            if rest.startswith("{"):
                blob, _ = _extract_balanced(rest, 0, "{", "}")
                if blob:
                    parsed = _parse_js_literal(blob)
                    if parsed is not None:
                        out.append(parsed)
            elif rest.startswith("["):
                blob, _ = _extract_balanced(rest, 0, "[", "]")
                if blob:
                    parsed = _parse_js_literal(blob)
                    if parsed is not None:
                        out.append(parsed)
            pos = idx + len(marker)
    return out


def _extract_rsc_payloads(script_text: str) -> list[str]:
    chunks: list[str] = []
    markers = ("__next_f.push(", "__next_f||[]).push(")
    pos = 0
    total_chars = 0
    while pos < len(script_text) and len(chunks) < MAX_RSC_CHUNKS and total_chars < MAX_TOTAL_PAYLOAD_CHARS:
        best_idx = -1
        best_len = 0
        for marker in markers:
            idx = script_text.find(marker, pos)
            if idx != -1 and (best_idx == -1 or idx < best_idx):
                best_idx = idx
                best_len = len(marker)
        if best_idx == -1:
            break
        start = best_idx + best_len
        while start < len(script_text) and script_text[start].isspace():
            start += 1
        if start < len(script_text) and script_text[start] == "[":
            blob, end = _extract_balanced(script_text, start, "[", "]")
            pos = max(end, start + 1)
            if not blob:
                continue
            arr = _loads_json_safe(blob)
            if not isinstance(arr, list) or len(arr) < 2:
                continue
            payload = arr[1]
            if isinstance(payload, str):
                chunks.append(payload)
                total_chars += len(payload)
        else:
            pos = start + 1
    return chunks


def _parse_rsc_lines(chunks: list[str]) -> list[Any]:
    combined = "".join(chunks)
    if len(combined) > MAX_TOTAL_PAYLOAD_CHARS:
        combined = combined[:MAX_TOTAL_PAYLOAD_CHARS]
    objects: list[Any] = []
    for line in combined.splitlines():
        if not line or len(line) < 3:
            continue
        colon = line.find(":")
        if colon <= 0 or colon > 12:
            continue
        payload = line[colon + 1:]
        if not payload:
            continue
        # Ignore module imports (I), preload hints (HL), errors (E), debug (D).
        if payload[0] not in "{[":
            continue
        parsed = _loads_json_safe(payload)
        if parsed is not None:
            objects.append(parsed)
    return objects


class _Extractor:
    def __init__(self, page_url: str = "", domain: str = "", company_name: str = "", deadline: float | None = None):
        self.page_url = page_url or None
        self.domain = cm._host_without_www(domain) if domain else ""
        self.company_name = company_name or ""
        self.brand_tokens = _company_brand_tokens(self.company_name, self.domain)
        self.deadline = deadline
        self.people_by_name: dict[str, dict[str, Any]] = {}
        self.excluded_by_name: dict[str, dict[str, Any]] = {}
        self.emails: list[str] = []
        self.email_sources: dict[str, str] = {}
        self._seen_emails: set[str] = set()
        self._excluded_emails: set[str] = set()
        self.company_lis: list[str] = []
        self.headcounts: set[int] = set()
        self.size_bands: set[tuple[int, int]] = set()
        self.build_id: str | None = None
        self.cms_hints: list[str] = []
        self.payload_types: list[str] = []
        self._visited_nodes = 0
        self._email_claims: dict[str, set[str]] = {}
        self._li_claims: dict[str, set[str]] = {}

    def add_hint(self, hint: str) -> None:
        if hint and hint not in self.cms_hints:
            self.cms_hints.append(hint)

    def add_payload_type(self, ptype: str) -> None:
        if ptype and ptype not in self.payload_types:
            self.payload_types.append(ptype)

    def add_email(self, raw_email: str, source_url: str | None = None) -> str | None:
        em = cm._clean_email(raw_email)
        if not em or cm.is_boilerplate_email(em) or em in self._excluded_emails:
            return None
        host = em.partition("@")[2]
        if host in cm._FREEMAIL_DOMAINS:
            return None
        if self.domain and not cm._matches_company_email_domain(host, self.domain):
            return None
        if em not in self._seen_emails:
            self._seen_emails.add(em)
            self.emails.append(em)
        src = source_url or self.page_url
        if src:
            self.email_sources.setdefault(em, src)
        return em

    def _exclude_email(self, raw_email: str | None) -> None:
        if not raw_email:
            return
        em = cm._clean_email(raw_email)
        if em and not cm.is_generic_email(em):
            self._excluded_emails.add(em)

    def add_company_li(self, raw_li: str) -> None:
        li = cm._clean_linkedin(raw_li)
        if li and "/company/" in li and li not in self.company_lis:
            self.company_lis.append(li)

    def record_person(
        self,
        *,
        name: str,
        title: str,
        email: str | None,
        linkedin_url: str | None,
        provider: str,
        source_url: str | None = None,
        evidence: str | None = None,
    ) -> None:
        cat = cm.role_category(title)
        is_excluded_role = _is_excluded_role_title(title)
        if cat == "other" and not is_excluded_role:
            return
        src = source_url or self.page_url
        if email:
            cleaned_em = cm._clean_email(email)
            if cleaned_em and not cm.is_boilerplate_email(cleaned_em):
                host = cleaned_em.partition("@")[2]
                if host not in cm._FREEMAIL_DOMAINS and (
                    not self.domain or cm._matches_company_email_domain(host, self.domain)
                ):
                    email = cleaned_em
                else:
                    email = None
            else:
                email = None
        if email:
            if is_excluded_role:
                self._exclude_email(email)
            else:
                self.add_email(email, source_url=src)
            if cm.is_generic_email(email):
                email = None
        role_kind = "recruiter" if (is_excluded_role and cat not in {"hr", "recruiter"}) else _role_kind(title)
        record: dict[str, Any] = {
            "name": name,
            "title": title,
            "email": email,
            "email_status": "unverified" if email else "unknown",
            "linkedin_url": linkedin_url,
            "provider": provider,
            "source_url": src,
            "evidence": _truncate_evidence(evidence or f"{name} — {title}"),
            "department": _dept_hint(title),
            "role_kind": role_kind,
        }
        key = name.lower()
        target = self.excluded_by_name if is_excluded_role else self.people_by_name
        if is_excluded_role:
            # Ensure a previously seen non-HR record for the same person is moved out.
            removed = self.people_by_name.pop(key, None)
            if removed and removed.get("email"):
                self._exclude_email(removed["email"])
        elif key in self.excluded_by_name:
            if record.get("email"):
                self._exclude_email(record["email"])
            return
        prev = target.get(key)
        if not prev:
            target[key] = record
        else:
            if not prev.get("email") and record.get("email"):
                prev["email"] = record["email"]
                prev["email_status"] = record["email_status"]
            if not prev.get("linkedin_url") and record.get("linkedin_url"):
                prev["linkedin_url"] = record["linkedin_url"]
            prev_rank = _ROLE_PRIORITY.get(cm.role_category(prev.get("title") or ""), 0)
            new_rank = _ROLE_PRIORITY.get(cat, 0)
            if new_rank > prev_rank or (new_rank == prev_rank and len(title) > len(prev.get("title") or "")):
                prev["title"] = title
                prev["department"] = record["department"]
                prev["role_kind"] = record["role_kind"]
                prev["evidence"] = record["evidence"]
        if record.get("email"):
            self._email_claims.setdefault(record["email"], set()).add(key)
        if record.get("linkedin_url"):
            self._li_claims.setdefault(record["linkedin_url"], set()).add(key)

    def _strip_cross_person_collisions(self) -> None:
        shared_emails = {em for em, owners in self._email_claims.items() if len(owners) > 1}
        shared_lis = {li for li, owners in self._li_claims.items() if len(owners) > 1}
        for bucket in (self.people_by_name, self.excluded_by_name):
            for rec in bucket.values():
                if rec.get("email") in shared_emails:
                    rec["email"] = None
                    rec["email_status"] = "unknown"
                if rec.get("linkedin_url") in shared_lis:
                    rec["linkedin_url"] = None

    def _pick_best_company_li(self) -> str | None:
        if not self.company_lis:
            return None
        brand_compact = re.sub(r"[^a-z0-9]", "", cm._brand_label(self.domain).lower())

        def _score(li: str) -> tuple[int, int, int, int]:
            slug = li.rstrip("/").rsplit("/", 1)[-1].lower()
            slug_compact = re.sub(r"[^a-z0-9]", "", slug)
            exact = int(bool(brand_compact and slug_compact == brand_compact))
            contains = int(bool(brand_compact and len(brand_compact) >= 4 and brand_compact in slug_compact))
            hits = sum(1 for tok in self.brand_tokens if len(tok) >= 4 and tok in slug_compact)
            return (exact, contains, hits, -len(slug))

        return max(self.company_lis, key=_score)

    def _extract_person_contact(
        self, obj: dict[str, Any]
    ) -> tuple[str | None, str | None, list[str]]:
        """Extract email and LinkedIn strictly from this person dict (no sibling walking)."""
        personal_emails: list[str] = []
        all_emails: list[str] = []
        found_lis: list[str] = []

        def _scan_dict(d: dict[str, Any], depth: int) -> None:
            for k in _EMAIL_KEYS:
                if k in d and d[k] is not None:
                    vals = d[k] if isinstance(d[k], list) else [d[k]]
                    for v in vals[:8]:
                        if isinstance(v, str):
                            for em in _extract_emails_from_text(v, domain=self.domain, allow_generic=True):
                                if em not in all_emails:
                                    all_emails.append(em)
                                if not cm.is_generic_email(em) and em not in personal_emails:
                                    personal_emails.append(em)
            for k in _LINKEDIN_KEYS:
                if k in d and d[k] is not None:
                    p_lis, _ = _extract_linkedin_from_value(d[k])
                    for li in p_lis:
                        if li not in found_lis:
                            found_lis.append(li)
            if depth < 2:
                for subk in _SOCIAL_SUBKEYS:
                    sub = d.get(subk)
                    if isinstance(sub, dict) and not self._looks_like_person_dict(sub):
                        _scan_dict(sub, depth + 1)
                    elif isinstance(sub, list) and subk in {"socialLinks", "social_links", "socials", "links", "profiles"}:
                        for item in sub[:12]:
                            p_lis, _ = _extract_linkedin_from_value(item)
                            for li in p_lis:
                                if li not in found_lis:
                                    found_lis.append(li)

        _scan_dict(obj, 0)
        email = personal_emails[0] if len(personal_emails) == 1 else None
        linkedin_url = found_lis[0] if len(found_lis) == 1 else None
        return email, linkedin_url, all_emails

    def _looks_like_person_dict(self, obj: dict[str, Any]) -> bool:
        has_name = any(isinstance(obj.get(k), str) and obj.get(k).strip() for k in _PERSON_NAME_KEYS)
        has_split = any(isinstance(obj.get(k), str) for k in _FIRST_NAME_KEYS) and any(
            isinstance(obj.get(k), str) for k in _LAST_NAME_KEYS
        )
        return has_name or has_split

    def _quarantine_dict_emails_if_hr(self, obj: dict[str, Any]) -> None:
        for k in _TITLE_KEYS:
            raw_t = obj.get(k)
            if raw_t is None:
                continue
            items = raw_t if isinstance(raw_t, list) else [raw_t]
            for entry in items[:4]:
                t = _clean_title(entry)
                if t and _is_excluded_role_title(t):
                    _, _, all_emails = self._extract_person_contact(obj)
                    for em in all_emails:
                        self._exclude_email(em)
                    return

    def _lines_have_excluded_role(self, lines: list[str]) -> bool:
        for ln in lines:
            if len(ln) > 75 or "@" in ln or "http" in ln.lower():
                continue
            t = _clean_title(ln)
            if t and _is_excluded_role_title(t):
                return True
        return False

    def _extract_person_from_dict(
        self,
        obj: dict[str, Any],
        *,
        provider: str,
        source_url: str | None,
        default_title: str | None = None,
    ) -> bool:
        if _has_excluded_label(obj):
            return False
        if _is_foreign_org_field(obj, self.company_name, self.domain):
            return False

        raw_name: Any = ""
        for k in _PERSON_NAME_KEYS:
            val = obj.get(k)
            if val is not None and val != "":
                raw_name = val
                break
        if not raw_name:
            first = next((obj.get(k) for k in _FIRST_NAME_KEYS if isinstance(obj.get(k), str) and obj.get(k).strip()), "")
            last = next((obj.get(k) for k in _LAST_NAME_KEYS if isinstance(obj.get(k), str) and obj.get(k).strip()), "")
            if first and last:
                raw_name = f"{first.strip()} {last.strip()}"

        name = _clean_name(raw_name, self.brand_tokens)
        # WordPress/Contentful sometimes puts the person name in "title" and role in "role"/"position".
        name_from_title = False
        if not name and isinstance(obj.get("title"), (str, dict)):
            alt_role = any(obj.get(k) for k in ("role", "position", "jobTitle", "job_title", "designation"))
            if alt_role:
                name = _clean_name(obj["title"], self.brand_tokens)
                name_from_title = bool(name)
        if not name:
            self._quarantine_dict_emails_if_hr(obj)
            return False

        titles: list[str] = []
        for k in _TITLE_KEYS:
            if name_from_title and k == "title":
                continue
            raw_t = obj.get(k)
            if raw_t is None:
                continue
            items = raw_t if isinstance(raw_t, list) else [raw_t]
            for entry in items[:4]:
                t = _clean_title(entry)
                if not t or _is_foreign_company_title(t, self.company_name, self.domain):
                    continue
                if cm.role_category(t) == "other" and not _is_excluded_role_title(t):
                    continue
                if t.lower() not in {x.lower() for x in titles}:
                    titles.append(t)

        if not titles and default_title:
            dt = _clean_title(default_title)
            if dt and not _is_foreign_company_title(dt, self.company_name, self.domain):
                titles.append(dt)
        if not titles:
            return False

        # Reject bios that explicitly describe a former/investor/advisor role without a strong company match.
        bio = obj.get("bio") or obj.get("description")
        if isinstance(bio, dict) and "rendered" in bio:
            bio = bio.get("rendered")
        if isinstance(bio, str) and _BIO_EXCLUDED_START_RE.search(bio[:120]):
            return False

        titles.sort(key=lambda t: (_ROLE_PRIORITY.get(cm.role_category(t), 0), len(t)), reverse=True)
        best_title = titles[0]
        if len(titles) >= 2 and cm.role_category(best_title) == "founder":
            second = next((t for t in titles[1:] if cm.role_category(t) in {"dept_head", "exec"}), None)
            if second and second.lower() not in best_title.lower():
                combined = f"{best_title} & {second}"
                if len(combined) <= 75:
                    best_title = combined

        email, linkedin_url, all_emails = self._extract_person_contact(obj)
        is_excluded_role = _is_excluded_role_title(best_title)
        if is_excluded_role:
            for em in all_emails:
                self._exclude_email(em)
        else:
            for em in all_emails:
                self.add_email(em, source_url=source_url)
        evidence = f"{name} — {best_title}"
        if email:
            evidence = f"{evidence} ({email})"
        self.record_person(
            name=name,
            title=best_title,
            email=email,
            linkedin_url=linkedin_url,
            provider=provider,
            source_url=source_url,
            evidence=evidence,
        )
        return True

    def _is_rsc_element(self, node: Any) -> bool:
        return (
            isinstance(node, list)
            and len(node) == 4
            and node[0] == "$"
            and isinstance(node[1], str)
            and isinstance(node[3], dict)
        )

    def _rsc_text_and_links(self, node: Any, depth: int = 0) -> tuple[list[str], list[str], list[str], bool]:
        """Collect (lines, mailto_emails, linkedin_in_urls, excluded) inside one RSC card."""
        if depth > 6 or _timed_out(self.deadline):
            return [], [], [], False
        self._visited_nodes += 1
        if self._visited_nodes > MAX_NODES_VISITED:
            return [], [], [], False
        if isinstance(node, str):
            txt = re.sub(r"\s+", " ", node).strip()
            return ([txt] if txt else []), [], [], False
        if isinstance(node, list):
            if self._is_rsc_element(node):
                tag = node[1].lower()
                props = node[3]
                if tag in {"blockquote", "script", "style", "noscript"}:
                    return [], [], [], True
                lines: list[str] = []
                mailtos: list[str] = []
                lis: list[str] = []
                href = props.get("href")
                if isinstance(href, str):
                    if href.lower().startswith("mailto:"):
                        mailtos.extend(_extract_emails_from_text(href, domain=self.domain, allow_generic=False))
                    elif "linkedin.com/in/" in href.lower():
                        p_lis, _ = _extract_linkedin_from_value(href)
                        lis.extend(p_lis)
                    elif "linkedin.com/company/" in href.lower():
                        _, c_lis = _extract_linkedin_from_value(href)
                        for cl in c_lis:
                            self.add_company_li(cl)
                children = props.get("children")
                if children is not None:
                    cl, cmails, clis, excl = self._rsc_text_and_links(children, depth + 1)
                    if excl:
                        return [], [], [], True
                    if tag in {"h1", "h2", "h3", "h4", "h5", "h6", "p", "dt", "dd", "figcaption"}:
                        joined = " ".join(cl).strip()
                        if joined:
                            lines.append(joined)
                    else:
                        lines.extend(cl)
                    mailtos.extend(cmails)
                    lis.extend(clis)
                return lines, mailtos, lis, False
            all_lines: list[str] = []
            all_mails: list[str] = []
            all_lis: list[str] = []
            for item in node[:40]:
                cl, cmails, clis, excl = self._rsc_text_and_links(item, depth + 1)
                if excl:
                    continue
                all_lines.extend(cl)
                all_mails.extend(cmails)
                all_lis.extend(clis)
            return all_lines, all_mails, all_lis, False
        return [], [], [], False

    def _walk_rsc_card(self, node: Any, provider: str, source_url: str | None, depth: int = 0) -> bool:
        """Walk React RSC element tree innermost-first to avoid cross-card leakage."""
        if depth > MAX_JSON_DEPTH or _timed_out(self.deadline):
            return False
        self._visited_nodes += 1
        if self._visited_nodes > MAX_NODES_VISITED:
            return False
        if isinstance(node, list) and not self._is_rsc_element(node):
            found = False
            for item in node[:80]:
                if self._walk_rsc_card(item, provider, source_url, depth + 1):
                    found = True
            return found
        if not self._is_rsc_element(node):
            return False
        tag = node[1].lower()
        props = node[3]
        if tag in {"blockquote", "script", "style", "noscript"}:
            return False
        # First let children claim cards (innermost-first).
        child_claimed = False
        children = props.get("children")
        if children is not None:
            child_claimed = self._walk_rsc_card(children, provider, source_url, depth + 1)
        # Also walk non-children props as structured JSON data!
        for k, v in props.items():
            if k in {"children", "className", "style", "id", "key", "ref"}:
                continue
            self.walk(v, provider=provider, source_url=source_url, depth=depth + 1, parent_key=k)
        if child_claimed or tag not in {"article", "li", "figure", "div", "tr", "section"}:
            return child_claimed
        lines, mailtos, lis, excl = self._rsc_text_and_links(node)
        if excl or not (1 <= len(lines) <= 10):
            return False
        full_txt = "\n".join(lines)
        if not (10 <= len(full_txt) <= 700) or _CARD_FOOTER_REJECT_RE.search(full_txt):
            return False
        if any(_EXCLUDED_SECTION_RE.fullmatch(ln.strip()) for ln in lines):
            return False
        uniq_mails = list(dict.fromkeys(mailtos))
        uniq_lis = list(dict.fromkeys(lis))
        if len(uniq_mails) > 1 or len(uniq_lis) > 1:
            return False
        person = self._person_from_lines(lines)
        if not person:
            if uniq_mails and self._lines_have_excluded_role(lines):
                for em in uniq_mails:
                    self._exclude_email(em)
            return False
        name, title = person
        self.record_person(
            name=name,
            title=title,
            email=uniq_mails[0] if uniq_mails else None,
            linkedin_url=uniq_lis[0] if uniq_lis else None,
            provider=provider,
            source_url=source_url,
            evidence=f"{name} — {title}",
        )
        return True

    def _person_from_lines(self, lines: list[str]) -> tuple[str, str] | None:
        title_idx: int | None = None
        best_title = ""
        for idx, ln in enumerate(lines):
            if len(ln) > 75 or "@" in ln or "http" in ln.lower():
                continue
            t = _clean_title(ln)
            if t and not _is_foreign_company_title(t, self.company_name, self.domain) and (
                cm.role_category(t) != "other" or _is_excluded_role_title(t)
            ):
                title_idx = idx
                best_title = t
                break
        if title_idx is None:
            return None
        name = ""
        for offset in (-1, 1):
            j = title_idx + offset
            if 0 <= j < len(lines):
                cand = _clean_name(lines[j], self.brand_tokens)
                if cand:
                    name = cand
                    break
        if not name:
            return None
        return name, best_title

    def walk(
        self,
        node: Any,
        *,
        provider: str,
        source_url: str | None = None,
        depth: int = 0,
        parent_key: str = "",
        default_title: str | None = None,
        allow_headcount: bool = True,
    ) -> None:
        if depth > MAX_JSON_DEPTH or _timed_out(self.deadline):
            return
        self._visited_nodes += 1
        if self._visited_nodes > MAX_NODES_VISITED:
            return

        if isinstance(node, str):
            low = node.lower()
            if "@" in node or "mailto:" in low or "[at]" in low or "(at)" in low or "\\u0040" in low:
                for em in _extract_emails_from_text(node, domain=self.domain, allow_generic=True):
                    self.add_email(em, source_url=source_url)
            if "linkedin.com/company/" in low:
                _, c_lis = _extract_linkedin_from_value(node)
                for cl in c_lis:
                    self.add_company_li(cl)
            if allow_headcount and _norm_key(parent_key) in _COMPANY_TEXT_KEYS:
                hc, sb = _extract_headcount_text(node)
                self.headcounts.update(hc)
                self.size_bands.update(sb)
            return

        if isinstance(node, list):
            if self._is_rsc_element(node):
                self._walk_rsc_card(node, provider=provider, source_url=source_url, depth=depth)
                return
            for item in node[:300]:
                self.walk(
                    item,
                    provider=provider,
                    source_url=source_url,
                    depth=depth + 1,
                    parent_key=parent_key,
                    default_title=default_title,
                    allow_headcount=allow_headcount,
                )
            return

        if not isinstance(node, dict):
            return

        norm_pk = _norm_key(parent_key)
        if norm_pk in _EXCLUDED_CONTAINER_KEYS:
            return
        if _has_excluded_label(node):
            return

        # Skip headcount & generic person mining inside job listings (allow explicit hiringManager sub-objects).
        in_jobs = norm_pk in _JOB_CONTAINER_KEYS
        if in_jobs:
            hm = node.get("hiringManager") or node.get("hiring_manager")
            if isinstance(hm, dict):
                self._extract_person_from_dict(hm, provider=provider, source_url=source_url, default_title="Hiring Manager")
            return

        # Foreign company sub-object check for headcount/company LinkedIn.
        foreign_obj = _is_foreign_org_field(node, self.company_name, self.domain)
        if foreign_obj:
            return

        # Extract person if this object matches a person shape.
        sub_default = default_title or ("Founder" if norm_pk in _FOUNDER_CONTAINER_KEYS else None)
        extracted_person = self._extract_person_from_dict(
            node,
            provider=provider,
            source_url=source_url,
            default_title=sub_default,
        )

        # Structured headcount keys belong to the company, not individual person dicts.
        if allow_headcount and not extracted_person:
            for k, v in node.items():
                nk = _norm_key(k)
                if nk in _HEADCOUNT_KEYS:
                    hc, sb = _parse_headcount_value(v)
                    self.headcounts.update(hc)
                    self.size_bands.update(sb)
                elif k in {"sameAs", "linkedin", "linkedinUrl", "linkedin_url", "social", "socials", "socialLinks"}:
                    _, c_lis = _extract_linkedin_from_value(v)
                    for cl in c_lis:
                        self.add_company_li(cl)

        for k, v in node.items():
            nk = _norm_key(k)
            if nk in _SKIP_WALK_KEYS or nk in _EXCLUDED_CONTAINER_KEYS:
                continue
            if extracted_person and k in _SOCIAL_SUBKEYS:
                # Contact sub-dict was already inspected strictly for this person; don't re-walk as loose objects.
                continue
            child_default = "Founder" if nk in _FOUNDER_CONTAINER_KEYS else (
                "Hiring Manager" if nk == "hiringmanager" else None
            )
            child_allow_hc = allow_headcount and not extracted_person and nk not in _JOB_CONTAINER_KEYS
            self.walk(
                v,
                provider=provider,
                source_url=source_url,
                depth=depth + 1,
                parent_key=k,
                default_title=child_default,
                allow_headcount=child_allow_hc,
            )

    def ingest_html_fragment(
        self,
        html: str,
        *,
        provider: str,
        source_url: str | None = None,
        allow_headcount: bool = False,
    ) -> None:
        if not html or _timed_out(self.deadline):
            return
        soup = BeautifulSoup(html[:MAX_SCRIPT_CHARS], "html.parser")
        for tag in soup(["script", "style", "noscript", "template"]):
            tag.decompose()

        excluded_ids: set[int] = set()
        for bq in soup.find_all("blockquote"):
            excluded_ids.add(id(bq))
            for desc in bq.find_all(True):
                excluded_ids.add(id(desc))
        for heading in soup.find_all(["h1", "h2", "h3", "h4"]):
            htxt = heading.get_text(" ", strip=True)
            if htxt and len(htxt) <= 60 and _EXCLUDED_SECTION_RE.search(htxt):
                sec = heading.find_parent(["section", "article"]) or heading.find_parent("div")
                if sec is None or len(sec.get_text(" ", strip=True)) > 4000:
                    continue
                other_headings = [
                    h.get_text(" ", strip=True)
                    for h in sec.find_all(["h1", "h2", "h3", "h4"])
                    if h is not heading
                ]
                if any(re.search(r"\b(?:team|leadership|founders?|executives?|people)\b", oh, re.I) for oh in other_headings):
                    continue
                excluded_ids.add(id(sec))
                for desc in sec.find_all(True):
                    excluded_ids.add(id(desc))

        claimed_ancestors: set[int] = set()
        candidates = soup.find_all(["article", "li", "figure", "div", "tr"])
        for el in reversed(candidates):
            if _timed_out(self.deadline):
                break
            if id(el) in excluded_ids or id(el) in claimed_ancestors:
                continue
            if len(el.find_all(["h2", "h3", "h4"])) > 1:
                continue
            raw_text = el.get_text("\n", strip=True)
            if not (10 <= len(raw_text) <= 800) or _CARD_FOOTER_REJECT_RE.search(raw_text):
                continue
            lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw_text.splitlines() if ln.strip()]
            if not (1 <= len(lines) <= 10):
                continue
            mailtos: list[str] = []
            lis: list[str] = []
            for a in el.find_all("a", href=True):
                href = str(a["href"]).strip()
                if href.startswith("//"):
                    href = "https:" + href
                if href.lower().startswith("mailto:"):
                    mailtos.extend(_extract_emails_from_text(href, domain=self.domain, allow_generic=False))
                elif "linkedin.com/in/" in href.lower():
                    p_lis, _ = _extract_linkedin_from_value(href)
                    lis.extend(p_lis)
            uniq_mails = list(dict.fromkeys(mailtos))
            uniq_lis = list(dict.fromkeys(lis))
            if len(uniq_mails) > 1 or len(uniq_lis) > 1:
                continue
            person = self._person_from_lines(lines)
            if not person:
                if uniq_mails and self._lines_have_excluded_role(lines):
                    for em in uniq_mails:
                        self._exclude_email(em)
                continue
            name, title = person
            self.record_person(
                name=name,
                title=title,
                email=uniq_mails[0] if uniq_mails else None,
                linkedin_url=uniq_lis[0] if uniq_lis else None,
                provider=provider,
                source_url=source_url,
                evidence=f"{name} — {title}",
            )
            for parent in el.parents:
                claimed_ancestors.add(id(parent))

        # Inline "Role: Name" / "Name (Role)" patterns outside excluded sections.
        for tag in soup.find_all(["p", "li", "dd"]):
            if id(tag) in excluded_ids or id(tag) in claimed_ancestors:
                continue
            txt = re.sub(r"\s+", " ", tag.get_text(" ", strip=True)).strip()
            if not (8 <= len(txt) <= 140):
                continue
            m_role = _INLINE_ROLE_NAME_RE.match(txt)
            if m_role:
                t = _clean_title(m_role.group(1))
                nm = _clean_name(m_role.group(2), self.brand_tokens)
                if t and nm and not _is_foreign_company_title(t, self.company_name, self.domain):
                    self.record_person(name=nm, title=t, email=None, linkedin_url=None, provider=provider, source_url=source_url, evidence=txt)
                    continue
            m_par = _INLINE_NAME_PAREN_ROLE_RE.match(txt)
            if m_par:
                nm = _clean_name(m_par.group(1), self.brand_tokens)
                t = _clean_title(m_par.group(2))
                if t and nm and not _is_foreign_company_title(t, self.company_name, self.domain):
                    self.record_person(name=nm, title=t, email=None, linkedin_url=None, provider=provider, source_url=source_url, evidence=txt)

        # Page-level emails & company LinkedIn URLs.
        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            if href.startswith("//"):
                href = "https:" + href
            if href.lower().startswith("mailto:"):
                for em in _extract_emails_from_text(href, domain=self.domain, allow_generic=True):
                    self.add_email(em, source_url=source_url)
            elif "linkedin.com/company/" in href.lower():
                _, c_lis = _extract_linkedin_from_value(href)
                for cl in c_lis:
                    self.add_company_li(cl)

        plain = soup.get_text("\n", strip=True)
        for em in _extract_emails_from_text(plain, domain=self.domain, allow_generic=True):
            self.add_email(em, source_url=source_url)
        if allow_headcount:
            hc, sb = _extract_headcount_text(plain)
            self.headcounts.update(hc)
            self.size_bands.update(sb)

    def result(self) -> dict[str, Any]:
        self._strip_cross_person_collisions()
        excluded_emails = set(self._excluded_emails)
        for rec in self.excluded_by_name.values():
            if rec.get("email"):
                excluded_emails.add(rec["email"])
        return {
            "people": list(self.people_by_name.values()),
            "excluded_people": list(self.excluded_by_name.values()),
            "emails": [em for em in self.emails if em not in excluded_emails],
            "email_sources": {k: v for k, v in self.email_sources.items() if k not in excluded_emails},
            "company_linkedin_url": self._pick_best_company_li(),
            "headcount_claims": sorted(self.headcounts),
            "size_bands": sorted(self.size_bands),
            "build_id": self.build_id,
            "cms_hints": list(self.cms_hints),
            "payload_types": list(self.payload_types),
        }


def extract_spa_data(
    html: str,
    page_url: str = "",
    *,
    domain: str = "",
    company_name: str = "",
    deadline: float | None = None,
) -> dict[str, Any]:
    """Extract people, emails, LinkedIn URLs, headcount claims, and CMS hints from SPA HTML."""
    inferred_domain = domain or _domain_from_url_or_host(page_url)
    ext = _Extractor(page_url=page_url, domain=inferred_domain, company_name=company_name, deadline=deadline)
    if not html or not isinstance(html, str):
        return ext.result()

    bounded_html = html[:MAX_HTML_CHARS]
    low_html = bounded_html.lower()
    if "wp-content/" in low_html or "wp-includes/" in low_html or "/wp-json/" in low_html or "api.w.org" in low_html:
        ext.add_hint("wordpress")
    if "webflow" in low_html:
        ext.add_hint("webflow")
    if "framer" in low_html:
        ext.add_hint("framer")
    if "contentful" in low_html:
        ext.add_hint("contentful")
    if "___gatsby" in low_html or "gatsby-focus-wrapper" in low_html:
        ext.add_hint("gatsby")
    if "data-sveltekit" in low_html or "__sveltekit" in low_html:
        ext.add_hint("sveltekit")

    soup = BeautifulSoup(bounded_html, "html.parser")
    meta_gen = soup.find("meta", attrs={"name": re.compile(r"^generator$", re.I)})
    if meta_gen and "wordpress" in str(meta_gen.get("content") or "").lower():
        ext.add_hint("wordpress")

    # Astro islands carry HTML-entity-encoded typed JSON in the props attribute.
    for island in soup.find_all("astro-island"):
        if _timed_out(deadline):
            break
        ext.add_hint("astro")
        raw_props = island.get("props")
        if not raw_props or len(raw_props) > MAX_SCRIPT_CHARS:
            continue
        parsed = _loads_json_safe(html_lib.unescape(str(raw_props)))
        if parsed is not None:
            ext.add_payload_type("astro_island")
            ext.walk(_unwrap_astro_value(parsed), provider="spa_astro_island", source_url=page_url)

    rsc_chunks: list[str] = []
    total_payload = 0

    for script in soup.find_all("script"):
        if _timed_out(deadline) or total_payload >= MAX_TOTAL_PAYLOAD_CHARS:
            break
        sid = str(script.get("id") or "").strip()
        stype = str(script.get("type") or "").strip().lower()
        raw = script.string if script.string is not None else script.get_text()
        if not raw or not raw.strip():
            continue
        raw = raw[:MAX_SCRIPT_CHARS]
        total_payload += len(raw)

        # Skip JSON-LD here; parse_jsonld_and_meta owns application/ld+json.
        if "ld+json" in stype:
            continue

        # 1. Next.js Pages Router __NEXT_DATA__
        if sid == "__NEXT_DATA__":
            ext.add_hint("nextjs_pages")
            ext._visited_nodes = 0
            data = _loads_json_safe(raw)
            if isinstance(data, dict):
                ext.add_payload_type("next_data")
                bid = data.get("buildId")
                if isinstance(bid, str) and _VALID_BUILD_ID_RE.fullmatch(bid) and ".." not in bid:
                    ext.build_id = bid
                target = data.get("props", {}).get("pageProps", data) if isinstance(data.get("props"), dict) else data
                ext.walk(target, provider="spa_next_data", source_url=page_url)
            continue

        # 2. Nuxt 3 __NUXT_DATA__ (devalue flat array)
        if sid == "__NUXT_DATA__":
            ext.add_hint("nuxt")
            ext._visited_nodes = 0
            data = _loads_json_safe(raw)
            if data is not None:
                ext.add_payload_type("nuxt_data")
                expanded = _decode_nuxt_devalue(data)
                ext.walk(expanded, provider="spa_nuxt_data", source_url=page_url)
            continue

        # 3. Generic JSON script islands (Webflow/Framer/WordPress/Contentful/Gatsby/etc.)
        if "json" in stype or sid in {"__initial_data__", "__INITIAL_STATE__", "gatsby-chunk-mapping"}:
            ext._visited_nodes = 0
            data = _loads_json_safe(raw)
            if data is not None:
                ptype = "gatsby" if "gatsby" in sid.lower() else "json_island"
                prov = "spa_gatsby" if ptype == "gatsby" else "spa_json_island"
                ext.add_payload_type(ptype)
                ext.walk(data, provider=prov, source_url=page_url)
            continue

        # 4. Next.js App Router RSC push chunks
        if "__next_f.push(" in raw or "__next_f||[]).push(" in raw:
            ext.add_hint("nextjs_app")
            rsc_chunks.extend(_extract_rsc_payloads(raw))
            continue

        # 5. Nuxt 2 window.__NUXT__
        if "window.__NUXT__" in raw:
            ext.add_hint("nuxt")
            data = _parse_nuxt_iife(raw)
            if data is not None:
                ext.add_payload_type("nuxt_state")
                ext.walk(data, provider="spa_nuxt_state", source_url=page_url)

        # 6. Remix context / router data
        if "__remixContext" in raw or "__remixRouterData" in raw:
            ext.add_hint("remix")
            for obj in _extract_assigned_values(raw, ("__remixContext", "__remixRouterData")):
                ext.add_payload_type("remix")
                ext.walk(obj, provider="spa_remix", source_url=page_url)

        # 7. Gatsby embedded pageData
        if "window.pageData" in raw or "window.___pageData" in raw or "window.___chunkMapping" in raw:
            ext.add_hint("gatsby")
            for obj in _extract_assigned_values(raw, ("window.pageData", "window.___pageData")):
                ext.add_payload_type("gatsby")
                ext.walk(obj, provider="spa_gatsby", source_url=page_url)

        # 8. SvelteKit __sveltekit*.start(..., { data: [...] }) or __sveltekit globals
        if "__sveltekit" in raw or "kit.start(" in raw:
            ext.add_hint("sveltekit")
            for obj in _extract_assigned_values(raw, ("__sveltekit_data", "window.__sveltekit_data")):
                ext.add_payload_type("sveltekit")
                ext.walk(obj, provider="spa_sveltekit", source_url=page_url)
            start_idx = raw.find("kit.start(")
            if start_idx == -1:
                sk_idx = raw.find("__sveltekit")
                if sk_idx != -1:
                    start_idx = raw.find(".start(", sk_idx)
            if start_idx != -1:
                brace = raw.find("{", start_idx)
                if brace != -1 and brace - start_idx < 200:
                    blob, _ = _extract_balanced(raw, brace, "{", "}")
                    if blob:
                        parsed = _parse_js_literal(blob)
                        if parsed is not None:
                            ext.add_payload_type("sveltekit")
                            ext.walk(parsed, provider="spa_sveltekit", source_url=page_url)

    if rsc_chunks:
        ext.add_payload_type("rsc_push")
        for rsc_obj in _parse_rsc_lines(rsc_chunks):
            ext._visited_nodes = 0
            ext.walk(rsc_obj, provider="spa_rsc", source_url=page_url)

    return ext.result()


def _is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        return mapped.is_global
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj in _NAT64_WELL_KNOWN or ip_obj in _NAT64_LOCAL_USE:
            return False
        sixtofour = getattr(ip_obj, "sixtofour", None)
        if sixtofour is not None:
            return sixtofour.is_global
        teredo = getattr(ip_obj, "teredo", None)
        if teredo is not None:
            server, client = teredo
            return server.is_global and client.is_global
    return ip_obj.is_global


def _default_is_safe_url(url: str, *, resolve_dns: bool = True, cache: dict[str, bool] | None = None) -> bool:
    raw = str(url or "").strip()
    if not raw or "\\" in raw or any(ord(ch) <= 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        return False
    try:
        parsed = urlparse(raw)
        if parsed.port not in (None, 80, 443):
            return False
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        return _is_public_ip(ipaddress.ip_address(host))
    except ValueError:
        pass
    if "." not in host:
        return False
    if not resolve_dns:
        return True
    if cache is not None and host in cache:
        return cache[host]
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        if cache is not None:
            cache[host] = False
        return False
    ok = bool(infos)
    for info in infos:
        try:
            if not _is_public_ip(ipaddress.ip_address(info[4][0])):
                ok = False
                break
        except ValueError:
            ok = False
            break
    if cache is not None:
        cache[host] = ok
    return ok


def _same_origin(url_a: str, url_b: str) -> bool:
    try:
        pa, pb = urlparse(url_a), urlparse(url_b)
    except ValueError:
        return False
    return (
        pa.scheme.lower() == pb.scheme.lower()
        and (pa.hostname or "").lower().rstrip(".") == (pb.hostname or "").lower().rstrip(".")
        and (pa.port or (443 if pa.scheme.lower() == "https" else 80))
        == (pb.port or (443 if pb.scheme.lower() == "https" else 80))
    )


def _fetch_json_via_session(
    session: requests.Session,
    url: str,
    *,
    origin_url: str,
    is_safe_url: Callable[[str], bool],
    deadline: float | None = None,
) -> tuple[Any, str, str]:
    """Fetch JSON from one same-origin URL with SSRF, redirect, and size guards."""
    current = url
    for hop in range(MAX_REDIRECTS + 1):
        if _timed_out(deadline):
            return None, "timeout", current
        if not _same_origin(current, origin_url) or not is_safe_url(current):
            return None, "blocked", current
        timeout: tuple[float, float] = (CONNECT_TIMEOUT, READ_TIMEOUT)
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0.1:
                return None, "timeout", current
            timeout = (min(CONNECT_TIMEOUT, rem), min(READ_TIMEOUT, rem))
        resp = None
        try:
            resp = session.get(
                current,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=timeout,
                stream=True,
                allow_redirects=False,
            )
            if resp.status_code in _REDIRECT_CODES:
                loc = (getattr(resp, "headers", None) or {}).get("Location")
                if not loc or hop >= MAX_REDIRECTS:
                    return None, "error", current
                current = urljoin(current, loc)
                continue
            if resp.status_code in (403, 401):
                return None, "blocked", current
            if resp.status_code == 429:
                return None, "rate_limited", current
            if resp.status_code in (404, 410):
                return None, "not_found", current
            if resp.status_code != 200:
                return None, "error", current
            headers = getattr(resp, "headers", None) or {}
            ctype = str(headers.get("Content-Type") or "").lower()
            if ctype and "json" not in ctype:
                return None, "not_json", current
            cl = headers.get("Content-Length")
            if cl is not None:
                try:
                    if int(str(cl).strip()) > MAX_RESPONSE_BYTES:
                        return None, "too_large", current
                except ValueError:
                    pass
            chunks: list[bytes] = []
            size = 0
            for chunk in resp.iter_content(chunk_size=16384):
                if _timed_out(deadline):
                    return None, "timeout", current
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    return None, "too_large", current
                chunks.append(chunk)
            raw_text = b"".join(chunks).decode(getattr(resp, "encoding", None) or "utf-8", errors="replace")
            if not raw_text.strip():
                return None, "not_found", current
            if raw_text.lstrip().startswith("<") or _CHALLENGE_RE.search(raw_text[:1024]):
                return None, "blocked", current
            parsed = json.loads(raw_text, strict=False)
            if isinstance(parsed, dict) and _CAPTCHA_KEYS & {k.lower() for k in parsed.keys()}:
                return None, "blocked", current
            return parsed, "ok", current
        except json.JSONDecodeError:
            return None, "invalid_json", current
        except Exception:
            return None, "error", current
        finally:
            if resp is not None and hasattr(resp, "close"):
                try:
                    resp.close()
                except Exception:
                    pass
    return None, "error", current


def _ingest_wp_pages(ext: _Extractor, pages: Any, api_url: str, origin_url: str) -> None:
    if not isinstance(pages, list):
        return
    ext.add_payload_type("wp_json_pages")
    for page in pages[:12]:
        if not isinstance(page, dict):
            continue
        slug = str(page.get("slug") or "").strip().lower()
        title_raw = page.get("title")
        title_txt = str(title_raw.get("rendered") if isinstance(title_raw, dict) else (title_raw or ""))
        if _WP_SKIP_SLUG_RE.search(slug) or _WP_SKIP_SLUG_RE.search(title_txt):
            continue
        link = str(page.get("link") or "").strip()
        src = link if (link.startswith(("http://", "https://")) and _same_origin(link, origin_url)) else api_url
        content = page.get("content")
        html_body = str(content.get("rendered") if isinstance(content, dict) else (content or ""))
        excerpt = page.get("excerpt")
        excerpt_html = str(excerpt.get("rendered") if isinstance(excerpt, dict) else (excerpt or ""))
        allow_hc = bool(_WP_HEADCOUNT_SLUG_RE.match(slug))
        if html_body:
            ext.ingest_html_fragment(html_body, provider="spa_wp_json_pages", source_url=src, allow_headcount=allow_hc)
        if excerpt_html and allow_hc:
            ext.ingest_html_fragment(excerpt_html, provider="spa_wp_json_pages", source_url=src, allow_headcount=True)


def _ingest_wp_users(ext: _Extractor, users: Any, api_url: str) -> None:
    """Keep WP users only when they have a real person name plus role or company email."""
    if not isinstance(users, list):
        return
    ext.add_payload_type("wp_json_users")
    for user in users[:30]:
        if not isinstance(user, dict):
            continue
        raw_name = str(user.get("name") or "").strip()
        if not raw_name:
            continue
        # Reject admin/editor/agency usernames even if capitalized.
        tokens = [t.lower() for t in re.split(r"[^A-Za-zÀ-ÖØ-öø-ÿ]+", raw_name) if t]
        if any(t in _WP_USER_BAD_TOKENS for t in tokens):
            continue
        name = _clean_name(raw_name, ext.brand_tokens)
        if not name:
            continue
        desc = str(user.get("description") or "").strip()
        user_url = str(user.get("url") or "").strip()
        desc_emails = _extract_emails_from_text(f"{desc}\n{user_url}", domain=ext.domain, allow_generic=False)
        email = desc_emails[0] if len(desc_emails) == 1 else None
        p_lis, _ = _extract_linkedin_from_value([user_url, desc])
        linkedin_url = p_lis[0] if len(p_lis) == 1 else None

        role = ""
        for chunk in re.split(r"[\n\r.|•;]+", desc):
            chunk = chunk.strip()
            if not chunk:
                continue
            cand = _clean_title(chunk)
            if cand and cm.role_category(cand) != "other":
                if not _is_foreign_company_title(cand, ext.company_name, ext.domain):
                    role = cand
                    break
        if not role and cm.role_category(desc) != "other" and len(desc) <= 75:
            cand = _clean_title(desc)
            if cand and not _is_foreign_company_title(cand, ext.company_name, ext.domain):
                role = cand

        # Strict WP users gate: skip accounts lacking both a real role and a company email.
        if not role and not email:
            continue
        if not role:
            # Quarantine HR/recruiting accounts and their emails before touching ext.emails.
            if cm._HR_RE.search(desc) or cm._RECRUITER_RE.search(desc) or cm._JD_RECRUITER_RE.search(desc):
                ext._exclude_email(email)
                ext.record_person(
                    name=name,
                    title="HR",
                    email=email,
                    linkedin_url=linkedin_url,
                    provider="spa_wp_json_users",
                    source_url=api_url,
                    evidence=desc[:MAX_EVIDENCE_CHARS] or name,
                )
            else:
                ext.add_email(email, source_url=api_url)
            continue
        ext.record_person(
            name=name,
            title=role,
            email=email,
            linkedin_url=linkedin_url,
            provider="spa_wp_json_users",
            source_url=api_url,
            evidence=desc[:MAX_EVIDENCE_CHARS] or f"{name} — {role}",
        )


def probe_spa_cms(
    base_url: str,
    *,
    domain: str = "",
    company_name: str = "",
    build_id: str | None = None,
    cms_hints: tuple[str, ...] | list[str] = (),
    session: requests.Session | None = None,
    fetch_json: Callable[[str], Any] | None = None,
    is_safe_url: Callable[[str], bool] | None = None,
    max_requests: int = MAX_PROBE_REQUESTS,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Probe up to 3 same-origin public CMS/hydration JSON endpoints (SSRF-safe)."""
    parsed_base = urlparse(str(base_url or "").strip())
    origin_url = urlunparse((parsed_base.scheme.lower(), parsed_base.netloc.lower(), "", "", "", ""))
    inferred_domain = cm._host_without_www(domain or parsed_base.hostname or "")
    ext = _Extractor(page_url=base_url, domain=inferred_domain, company_name=company_name, deadline=deadline)
    if build_id and isinstance(build_id, str) and _VALID_BUILD_ID_RE.fullmatch(build_id) and ".." not in build_id:
        ext.build_id = build_id
    for hint in cms_hints or ():
        ext.add_hint(str(hint))

    cap = max(0, min(int(max_requests), MAX_PROBE_REQUESTS))
    statuses: dict[str, str] = {}
    requests_made = 0

    def _finish() -> dict[str, Any]:
        out = ext.result()
        out["requests_made"] = requests_made
        out["statuses"] = statuses
        return out

    if cap == 0:
        return _finish()
    if not origin_url or parsed_base.scheme.lower() not in {"http", "https"}:
        statuses["base"] = "blocked"
        return _finish()

    dns_cache: dict[str, bool] = {}
    if is_safe_url is not None:
        url_check = is_safe_url
    else:
        resolve = fetch_json is None
        url_check = lambda u: _default_is_safe_url(u, resolve_dns=resolve, cache=dns_cache)

    if not url_check(base_url) or not url_check(origin_url):
        statuses["base"] = "blocked"
        return _finish()
    if inferred_domain and not cm._is_same_or_subdomain(parsed_base.hostname, inferred_domain):
        statuses["base"] = "blocked"
        return _finish()

    owns_session = fetch_json is None and session is None
    sess = session
    if owns_session:
        sess = requests.Session()
        sess.trust_env = False

    def _call(target_url: str) -> tuple[Any, str, str]:
        nonlocal requests_made
        if not _same_origin(target_url, origin_url) or not url_check(target_url):
            return None, "blocked", target_url
        if _timed_out(deadline):
            return None, "timeout", target_url
        requests_made += 1
        if fetch_json is not None:
            try:
                data = fetch_json(target_url)
                if data is None:
                    return None, "not_found", target_url
                if isinstance(data, dict) and data.get("__status__"):
                    return None, str(data["__status__"]), target_url
                return data, "ok", target_url
            except Exception:
                return None, "error", target_url
        assert sess is not None
        return _fetch_json_via_session(
            sess, target_url, origin_url=origin_url, is_safe_url=url_check, deadline=deadline
        )

    try:
        hints_set = {str(h).lower() for h in ext.cms_hints}
        plan: list[tuple[str, str]] = []
        if ext.build_id:
            next_limit = 2 if ("wordpress" in hints_set and cap >= 3) else cap
            for route in _NEXT_ROUTES[:next_limit]:
                plan.append(("next_data", f"{origin_url}/_next/data/{ext.build_id}/{route}.json"))
        _NON_WP_HINTS = {"nextjs_app", "sveltekit", "remix", "astro", "webflow", "framer", "gatsby"}
        if "wordpress" in hints_set or (not ext.build_id and not (hints_set & _NON_WP_HINTS)):
            plan.append(("wp_pages", f"{origin_url}/wp-json/wp/v2/pages?slug={_WP_SLUGS}&per_page=10&_fields=id,slug,link,title,content,excerpt"))

        for kind, target_url in plan:
            if requests_made >= cap or _timed_out(deadline):
                break
            data, status, final_url = _call(target_url)
            statuses[f"{kind}:{urlparse(target_url).path}"] = status
            if status == "blocked" or status == "rate_limited":
                # Stop hammering an endpoint family once blocked/rate-limited.
                if kind == "next_data":
                    break
                continue
            if status != "ok" or data is None:
                continue
            if kind == "next_data":
                ext.add_payload_type("next_data_route")
                target = data.get("pageProps", data) if isinstance(data, dict) else data
                ext.walk(target, provider="spa_next_data_route", source_url=final_url)
            elif kind == "wp_pages":
                _ingest_wp_pages(ext, data, final_url, origin_url)

        # Probe /wp-json/wp/v2/users only as a last resort inside the remaining budget.
        wp_pages_status = statuses.get("wp_pages:/wp-json/wp/v2/pages")
        if (
            "wordpress" in hints_set
            and requests_made < cap
            and not _timed_out(deadline)
            and not ext.people_by_name
            and wp_pages_status not in {"blocked", "rate_limited"}
        ):
            users_url = f"{origin_url}/wp-json/wp/v2/users?per_page=20&_fields=id,name,slug,url,description,link"
            data, status, final_url = _call(users_url)
            statuses["wp_users:/wp-json/wp/v2/users"] = status
            if status == "ok" and data is not None:
                _ingest_wp_users(ext, data, final_url)

        return _finish()
    finally:
        if owns_session and sess is not None:
            sess.close()
