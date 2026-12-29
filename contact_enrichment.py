"""Find a founder (<30) or the hiring manager for each live board listing."""

import argparse
import concurrent.futures
import ipaddress
import json
import os
import re
import socket
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from dateutil.parser import isoparse
from requests.adapters import HTTPAdapter
from urllib3 import PoolManager, connectionpool
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util import connection as urllib3_connection

from contact_matching import (
    _CONTACT_POINT_SKIP_TYPES,
    _EMAIL_RE,
    _EXCLUDED_ROLE_RE,
    _INLINE_ROLE_NAME_RE,
    _LINKEDIN_COMPANY_RE,
    _LINKEDIN_IN_RE,
    _RECRUITING_GENERIC_LOCALS,
    _RESTRICTED_RE,
    _brand_label,
    candidate_status,
    company_candidates,
    department_match,
    matches_target,
    provider_rank,
    search_titles,
    work_email,
    _clean_email,
    _clean_linkedin,
    _deobfuscate_line,
    _host_without_www,
    _html_to_text_and_links,
    _is_same_or_subdomain,
    _looks_like_person_name,
    _matches_company_email_domain,
    founders_by_domain,
    classify_size,
    extract_jd_contacts,
    is_boilerplate_email,
    is_generic_email,
    normalize_email_status,
    role_category,
    select_company_contact,
    select_job_contact,
)
from outreach_exports import CSV_FIELDS as CSV_FIELDS
from outreach_exports import EMAIL_FIELDS, JOB_FIELDS, annotate_queue, job_export, recipient_rows, write_csv
from publishing import company_domain
from scraper_utils import fetch_all_rows as _fetch_all_rows, retry_call

USER_AGENT = "GFIContactEnrichment/1.0 (+https://growthforimpact.co)"
DEFAULT_REFRESH_DAYS = 90
DEFAULT_MAX_WORKERS = 6
DEFAULT_CRAWL_DEADLINE_SEC = 60.0
DEFAULT_RUN_BUDGET_SEC = 16 * 60
WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"
MAX_PAGE_BYTES = 512 * 1024
MAX_ROBOTS_BYTES = 128 * 1024
MAX_DOH_BYTES = 64 * 1024
MAX_WIKIDATA_BYTES = 1024 * 1024
MAX_HUNTER_VERIFICATIONS_PER_DOMAIN = 3
MAX_PAGES_PER_DOMAIN = 8
MAX_REDIRECTS = 4
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 8
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")

STATIC_SITE_PATHS = (
    "/about",
    "/about-us",
    "/team",
    "/leadership",
    "/founders",
    "/people",
    "/contact",
    "/careers",
)
_SKIP_LINK_EXTS = (
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
    ".css", ".js", ".json", ".xml", ".zip", ".tar", ".gz", ".mp4",
    ".mp3", ".webm", ".avi", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
)
_SKIP_DISCOVERY_PATH_RE = re.compile(
    r"/(?:case[\-_]?stud(?:y|ies)|blogs?|news|articles?|press|stor(?:y|ies)|events?|webinars?|"
    r"podcasts?|whitepapers?|resources?|insights?|portfolio|clients?|customers?|"
    r"testimonials?|projects?|gallery|videos?|media|skilldevelopment|accelerators?|"
    r"startups?|partners?|services?|solutions?|products?|software|waste[\-_]types?|"
    r"(?:our[\-_])?locations?|awards?|governance|annual[\-_]reports?|ethics|"
    r"company[\-_]reporting|grants?|employee[\-_]stories|our[\-_]responsibility|"
    r"sustainability[\-_]reports?|esg[\-_]reports?|investor(?:s|[\-_]relations)?|"
    r"fellows?|automation[\-_]systems)(?:/|$|-)",
    re.I,
)
_HEADCOUNT_ALLOWED_PATH_RE = re.compile(
    r"^/(?:(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:about|about-us|company|our-story|mission|"
    r"careers?|jobs?|karriere|ueber-uns|über-uns|who-we-are)?)?$",
    re.I,
)
_LOCALE_PREFIX_RE = re.compile(r"^/([a-z]{2}(?:-[a-z]{2})?)(?:/|$)", re.I)
_SPA_MARKER_RE = re.compile(
    r"(?:id=[\"'](?:root|app|__next|__nuxt)[\"']|data-reactroot|__NEXT_DATA__)",
    re.I,
)
_WIKIDATA_NON_ORG_DESC_RE = re.compile(
    r"\b(?:motorcycle|electric\s+scooter|video\s+game|album|film|movie|song|"
    r"television\s+series|novel|magazine|book|disambiguation|wikimedia)\b",
    re.I,
)
_DISCOVERY_TIER1_RE = re.compile(
    r"/(?:team|our-team|meet-the-team|leadership|leadership-team|leaders|founders?|"
    r"people|our-people|management|our-management|executives|execs|who-we-are|board|impressum)(?:/|\s|$)|"
    r"\b(?:our\s+team|team|leadership|founders?|meet\s+the\s+team|our\s+people|impressum|who\s+we\s+are)\b",
    re.I,
)
_DISCOVERY_TIER2_RE = re.compile(
    r"/(?:about|about-us|company|our-company|our-story|mission|ueber-uns|über-uns)(?:/|\s|$)|"
    r"\b(?:about(?:\s+us)?|our\s+story|our\s+company|über\s+uns)\b",
    re.I,
)
_DISCOVERY_TIER3_RE = re.compile(
    r"/(?:contact|contact-us|kontakt|careers?|jobs?|karriere|work-with-us|join-us|hiring)(?:/|\s|$)|"
    r"\b(?:contact(?:\s+us)?|kontakt|careers?|jobs?|karriere|join\s+us|work\s+with\s+us)\b",
    re.I,
)

_HEADCOUNT_PATTERNS = (
    # "team/company/staff of 45 people/employees/engineers"
    re.compile(
        r"\b(?:team|company|staff|workforce|organi[sz]ation)\s+of\s+"
        r"(?:over|more\s+than|nearly|around|about|approx\.?|approximately|~)?\s*"
        r"(\d{1,3}(?:,\d{3})*|\d{1,6})\s*\+?\s*"
        r"(?:people|employees|team\s+members|staff|professionals|engineers|scientists|"
        r"experts|specialists|colleagues|folks|individuals|humans|strong)\b",
        re.I,
    ),
    # "over/employ/have/with 80 employees / team members / FTEs / colleagues"
    re.compile(
        r"\b(?:over|more\s+than|nearly|around|about|approx\.?|approximately|"
        r"employ(?:s|ing)?|with|have|has|now|grew\s+to|grown\s+to|currently)\s+"
        r"(\d{1,3}(?:,\d{3})*|\d{1,6})\s*\+?\s*"
        r"(?:employees|full[\s\-]time\s+employees|ftes?|team\s+members|staff(?:\s+members)?|"
        r"colleagues|mitarbeiter(?:innen)?|mitarbeitende|"
        r"people\s+(?:worldwide|globally|across|strong|working|in\s+our\s+team|on\s+our\s+team))\b",
        re.I,
    ),
    # "120+ employees / team members / FTEs / headcount"
    re.compile(
        r"\b(\d{1,3}(?:,\d{3})*|\d{1,6})\s*\+?\s*"
        r"(?:employees|full[\s\-]time\s+employees|ftes?|team\s+members|staff\s+members|"
        r"headcount|mitarbeiter(?:innen)?|mitarbeitende)\b",
        re.I,
    ),
    # "25-person team / 40-member startup"
    re.compile(
        r"\b(\d{1,3}(?:,\d{3})*|\d{1,6})[\s\-]+(?:person|member|employee|people)\s+"
        r"(?:team|company|startup|organi[sz]ation|workforce|firm)\b",
        re.I,
    ),
    # "we are a 35+ people / we're 40 strong"
    re.compile(
        r"\b(?:we\s+are|we['’]re)\s+(?:a\s+)?(?:team\s+of\s+)?"
        r"(\d{1,3}(?:,\d{3})*|\d{1,6})\s*\+?\s*"
        r"(?:people|strong|employees|team\s+members|person\s+team)\b",
        re.I,
    ),
    # "headcount: 50" or "company size: 20-40"
    re.compile(
        r"\b(?:headcount|company\s+size|team\s+size|number\s+of\s+employees)\s*[:\-–]\s*"
        r"(\d{1,3}(?:,\d{3})*|\d{1,6})(?:\s*[-–]\s*(\d{1,3}(?:,\d{3})*|\d{1,6}))?\s*\+?\b",
        re.I,
    ),
)
_HEADCOUNT_PREV_REJECT_RE = re.compile(
    r"(?:\b(?:impacted|impacting|reached|reaching|helped|helping|served|serving|trained|"
    r"empowered|empowering|affected|benefited|connected|supporting|hiring\s+for|"
    r"looking\s+for|up\s+to|fewer\s+than|less\s+than|under|below|target(?:ing)?|"
    r"goal\s+of|plan(?:ning)?\s+to|since|founded\s+in|established\s+in|in|for|"
    r"marketing|sales|engineering|product|design|finance|hr|operations|legal|project|pod|squad)\s*$|"
    r"\b(?:partners?|customers?|clients?)(?:\s+(?:that|who|each|having))?"
    r"(?:\s+(?:with|of|have|has|employ(?:s|ing)?))?\s*$|"
    r"\b(?:manufacturing\s+plants?|ftse\s+100|top\s+companies|overseeing|prior\s+to|"
    r"led\s+a\s+diverse\s+business|training\s+took\s+place)\b)",
    re.I,
)
_HEADCOUNT_NEXT_REJECT_RE = re.compile(
    r"^\s*(?:million|billion|thousand|years?|yrs?|months?|days?|hours?|offices?|"
    r"countries|cities|locations?|clients?|customers?|partners?|projects?|schools?|"
    r"students?|beneficiaries|farmers?|households?|communities|lives|trees|tons?|tonnes?|"
    r"mw|gw|kw|kwh|mwh|usd|eur|inr|%|category|open\s+(?:roles|positions|jobs)|sites?|plants?|"
    r"installations?|investors?|alumni|speakers?|of\s+[A-Z])\b",
    re.I,
)

_SENTENCE_TITLE_VERB_RE = re.compile(
    r"\b(?:honored|honoured|named|appointed|announced|wins?|won|speaks?|speaking|"
    r"featured|interviewed|quoted|invests?|raised|launches?|launched|joins?|joined|"
    r"shares?|shared|discusses?|discussing|explains?|writes?|wrote|says?|said|"
    r"awarded|recognized|recognised|celebrates?|presents?|presented|received|"
    r"selected|shortlisted)\b",
    re.I,
)
_ALLOWED_TITLE_ORG_WORDS = {
    "india", "usa", "us", "uk", "vietnam", "asia", "europe", "emea", "apac", "amea",
    "americas", "america", "africa", "finland", "germany", "france", "sweden",
    "singapore", "dubai", "japan", "china", "united", "kingdom", "states", "ireland",
    "australia", "canada", "middle", "east", "west", "north", "south", "pacific",
    "global", "international", "regional", "worldwide", "group", "corporate", "sales",
    "marketing", "product", "products", "engineering", "operations", "finance",
    "legal", "hr", "human", "resources", "people", "talent", "culture", "practices",
    "sustainability", "strategy", "design", "growth", "policy", "technology",
    "communications", "procurement", "bd", "business", "development", "m&a",
    "grid", "automation", "high", "voltage", "bu", "unit", "division", "generics",
    "biosciences", "places", "services", "electronics", "mechanics", "vision",
    "platform", "environment", "power", "clean", "energy", "commercial", "supply",
    "compensation", "governance", "cyber", "risk", "social", "initiatives",
    "chief", "officer", "financial", "operating", "information", "executive",
    "secretary", "chairman", "chairperson", "treasurer", "counsel", "general",
    "technical", "scientific", "medical", "revenue", "digital", "analytics",
    "the", "and", "of", "for", "in", "to", "a", "&",
}
_OWN_TOKEN_STOPWORDS = {
    "group", "ltd", "pvt", "inc", "llc", "gmbh", "global", "solutions", "services",
    "energy", "labs", "tech", "technologies", "systems", "private", "limited",
    "initiative", "foundation", "projects", "india", "corp", "corporate", "company",
    "international", "zero", "waste", "clean", "electro", "electric", "power",
}
_FOREIGN_ENTITY_SUFFIX_RE = re.compile(
    r"\b(?:properties|holdings|group|corp|corporation|inc|ltd|limited|pvt|gmbh|llc|"
    r"bank|ventures|capital|motors|systems|technologies|solutions|moulders)\b",
    re.I,
)
_CARD_FOOTER_REJECT_RE = re.compile(
    r"©|all\s+rights\s+reserved|privacy\s+policy|terms\s+of\s+service|cookie\s+policy",
    re.I,
)
_ORG_TYPE_KEYWORDS = ("organization", "business", "corporation", "ngo")

def _company_brand_tokens(company_name="", domain=""):
    tokens = set()
    bl = re.sub(r"[^a-z0-9]", "", _brand_label(domain).lower())
    if len(bl) >= 3:
        tokens.add(bl)
    for w in re.split(r"[^a-z0-9]+", f"{company_name or ''} {_brand_label(domain)}".lower()):
        if len(w) >= 3 and w not in _OWN_TOKEN_STOPWORDS:
            tokens.add(w)
    return tokens


def _clean_title(raw_title):
    t = str(raw_title or "").strip()
    t = re.sub(r"^[^\w(]+", "", t)
    t = re.sub(r"[^\w.)]+$", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\bCo\s*-\s*founder\b", "Co-Founder", t, flags=re.I)
    if not t or len(t) > 75:
        return ""
    if t.endswith(".") and not re.search(r"\b(?:inc|ltd|jr|sr)\.$", t, re.I):
        return ""
    if _SENTENCE_TITLE_VERB_RE.search(t):
        return ""
    return t


def _is_foreign_company_title(title, company_name="", domain=""):
    """Reject investor/customer/testimonial titles referencing another organization."""
    t = str(title or "").strip()
    if not t:
        return False
    if _EXCLUDED_ROLE_RE.search(t):
        return True
    own_tokens = _company_brand_tokens(company_name, domain)

    def _matches_own(phrase):
        words = [w for w in re.split(r"[^a-z0-9]+", phrase.lower()) if len(w) >= 3]
        compact = re.sub(r"[^a-z0-9]", "", phrase.lower())
        if not own_tokens:
            return False
        return any(w in own_tokens for w in words) or any(tok in compact for tok in own_tokens if len(tok) >= 4)

    def _is_foreign_org_phrase(phrase):
        p = phrase.strip(" ,;:|—–-()")
        if not p:
            return False
        if _matches_own(p):
            return False
        words = [w for w in re.split(r"[^a-z0-9&]+", p.lower()) if w]
        if not words:
            return False
        if all(w in _ALLOWED_TITLE_ORG_WORDS for w in words):
            return False
        return True

    # Possessive brand prefix like "Apple's Vice President..."
    m_poss = re.match(r"^([A-Z][A-Za-z0-9&\-]+)['’]s\s+", t)
    if m_poss and _is_foreign_org_phrase(m_poss.group(1)):
        return True

    # Explicit "at <Org>" / "for <Org>" or "Founder/CEO/Director of <Org>"
    for m in re.finditer(
        r"\b(?:at|for)\s+([A-Z0-9][A-Za-z0-9&'\.\-]*(?:\s+[A-Z0-9][A-Za-z0-9&'\.\-]*){0,4})",
        t,
    ):
        if _is_foreign_org_phrase(m.group(1)):
            return True
    for m in re.finditer(
        r"\b(?:co[\s\-]?founder|founder|ceo|chief\s+executive(?:\s+officer)?|managing\s+director|"
        r"president|director|vp)\s+of\s+([A-Z0-9][A-Za-z0-9&'\.\-]*(?:\s+[A-Z0-9][A-Za-z0-9&'\.\-]*){0,4})",
        t,
        re.I,
    ):
        if _is_foreign_org_phrase(m.group(1)):
            return True

    # Comma/pipe-separated trailing org segments: "Group HR Director, Volex", "FOUNDER, STARLIT GROUP"
    parts = [p.strip() for p in re.split(r"[,|]", t) if p.strip()]
    if len(parts) >= 2:
        for seg in parts[1:]:
            # Allow pure role continuations like "President, Chief Financial Officer"
            if role_category(seg) != "other":
                continue
            if _is_foreign_org_phrase(seg):
                return True

    # Unpunctuated "VP Brookefield properties"
    m_ent = re.search(
        r"\b(?:vp|ceo|founder|co[\s\-]?founder|md|director)\s+([A-Z][A-Za-z0-9&\-]+(?:\s+[A-Za-z0-9&\-]+){1,3})",
        t,
        re.I,
    )
    if m_ent and _FOREIGN_ENTITY_SUFFIX_RE.search(m_ent.group(1)):
        if not _matches_own(m_ent.group(1)):
            return True
    return False


def _is_public_ip(ip_obj):
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        ip_obj = mapped
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj in _NAT64_WELL_KNOWN or ip_obj in _NAT64_LOCAL_USE:
            return False
        sixtofour = getattr(ip_obj, "sixtofour", None)
        if sixtofour is not None and not sixtofour.is_global:
            return False
        teredo = getattr(ip_obj, "teredo", None)
        if teredo is not None and (not teredo[0].is_global or not teredo[1].is_global):
            return False
    return ip_obj.is_global


def _resolve_public_ips(host):
    """Resolve host once and return validated global IP strings (rejecting any non-public IP)."""
    host = str(host).strip("[]")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return [str(literal)] if _is_public_ip(literal) else []
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    if not infos:
        return []
    ips = []
    for info in infos:
        addr = info[4][0]
        if not _is_public_ip(ipaddress.ip_address(addr)):
            return []
        if addr not in ips:
            ips.append(addr)
    return ips


class _PinnedPublicConnMixin:
    """Resolve and validate host IPs at connect time, then dial the pinned IP directly."""

    def _new_conn(self):
        try:
            ips = _resolve_public_ips(self._dns_host)
        except socket.gaierror as exc:
            raise NameResolutionError(self.host, self, exc) from exc
        except (ValueError, OSError) as exc:
            raise NewConnectionError(self, f"Failed to resolve {self.host}") from exc
        if not ips:
            raise NewConnectionError(self, f"Blocked non-public IP for {self.host}")
        last_exc = None
        for ip_str in ips:
            try:
                sock = urllib3_connection.create_connection(
                    (ip_str, self.port),
                    self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
                sys.audit("http.client.connect", self, self.host, self.port)
                return sock
            except socket.timeout as exc:
                last_exc = ConnectTimeoutError(
                    self,
                    f"Connection to {self.host} timed out. (connect timeout={self.timeout})",
                )
                last_exc.__cause__ = exc
            except OSError as exc:
                last_exc = NewConnectionError(self, f"Failed to establish a new connection: {exc}")
                last_exc.__cause__ = exc
        raise last_exc


class _PinnedHTTPConnection(_PinnedPublicConnMixin, HTTPConnection):
    pass


class _PinnedHTTPSConnection(_PinnedPublicConnMixin, HTTPSConnection):
    pass


class _PinnedHTTPConnectionPool(connectionpool.HTTPConnectionPool):
    ConnectionCls = _PinnedHTTPConnection


class _PinnedHTTPSConnectionPool(connectionpool.HTTPSConnectionPool):
    ConnectionCls = _PinnedHTTPSConnection


class _PinnedPublicIPAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        self._pool_connections = connections
        self._pool_maxsize = maxsize
        self._pool_block = block
        self.poolmanager = PoolManager(
            num_pools=connections,
            maxsize=maxsize,
            block=block,
            **pool_kwargs,
        )
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PinnedHTTPConnectionPool,
            "https": _PinnedHTTPSConnectionPool,
        }


def _configure_crawl_session(session):
    if not isinstance(session, requests.Session):
        return session
    session.trust_env = False
    for scheme in ("http://", "https://"):
        if type(session.adapters.get(scheme)) is HTTPAdapter:
            session.mount(scheme, _PinnedPublicIPAdapter())
    return session


def _close_response(resp):
    if isinstance(resp, requests.Response) and getattr(resp, "raw", None) is not None:
        resp.close()


def _read_bounded_json(resp, max_bytes):
    headers = getattr(resp, "headers", None) or {}
    cl = headers.get("Content-Length")
    if cl is not None:
        try:
            if int(str(cl).strip()) > max_bytes:
                _close_response(resp)
                return None
        except ValueError:
            pass
    if not isinstance(resp, requests.Response):
        return resp.json()
    chunks = []
    size = 0
    try:
        for chunk in resp.iter_content(chunk_size=16384):
            if not chunk:
                continue
            size += len(chunk)
            if size > max_bytes:
                return None
            chunks.append(chunk)
        if not chunks:
            return {}
        return json.loads(b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace"))
    finally:
        _close_response(resp)


def is_safe_public_url(url, resolve_dns=True, cache=None):
    """Reject non-http(s) schemes, credentials, local hostnames, and non-global IPs."""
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
    if not host:
        return False
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
        return _is_public_ip(ip_obj)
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
    if not infos:
        if cache is not None:
            cache[host] = False
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            if cache is not None:
                cache[host] = False
            return False
        if not _is_public_ip(ip_obj):
            if cache is not None:
                cache[host] = False
            return False
    if cache is not None:
        cache[host] = True
    return True


def _retry_after_seconds(resp, default_delay):
    header = (resp.headers or {}).get("Retry-After") if hasattr(resp, "headers") else None
    if header is None:
        return default_delay
    try:
        return max(0.0, min(float(str(header).strip()), 10.0))
    except ValueError:
        return default_delay


def _request_with_retry(method, url, *, session, max_retries=2, base_delay=0.6, **kwargs):
    """HTTP request with bounded exponential backoff on 429/5xx and transient transport errors."""
    last_exc = None
    for attempt in range(max_retries + 1):
        try:
            fn = getattr(session, method.lower())
            resp = fn(url, **kwargs)
            if resp.status_code not in RETRY_STATUS_CODES or attempt == max_retries:
                return resp
            delay = _retry_after_seconds(resp, min(base_delay * (2 ** attempt), 8.0))
            if hasattr(resp, "close"):
                resp.close()
            time.sleep(delay)
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_exc = exc
            if attempt == max_retries:
                raise
            time.sleep(min(base_delay * (2 ** attempt), 8.0))
    if last_exc:
        raise last_exc
    raise RuntimeError("unreachable")


def _safe_get(
    session,
    url,
    *,
    headers=None,
    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
    max_bytes=MAX_PAGE_BYTES,
    max_redirects=MAX_REDIRECTS,
    safe_hosts=None,
    allow_plain_text=False,
    robot_cache=None,
    deadline=None,
    domain=None,
):
    """GET a public http(s) URL with SSRF checks on every redirect hop and bounded byte reads."""
    current = url
    for hop in range(max_redirects + 1):
        if deadline is not None and time.monotonic() >= deadline:
            return None, None
        if domain and (not is_safe_public_url(current, resolve_dns=False)
                       or not _is_same_or_subdomain(urlparse(current).hostname, domain)):
            return None, None
        if not is_safe_public_url(current, resolve_dns=True, cache=safe_hosts):
            return None, None
        parsed = urlparse(current)
        origin = f"{parsed.scheme}://{parsed.netloc}".lower()
        if robot_cache is not None:
            rp = robot_cache.get(origin)
            if rp is None:
                rp = _load_robots(origin, session, safe_hosts=safe_hosts, deadline=deadline, domain=domain)
                robot_cache[origin] = rp
            if not rp.can_fetch(USER_AGENT, current):
                return None, None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                return None, None
            timeout = tuple(min(t, remaining) for t in timeout)
        resp = None
        try:
            resp = session.get(
                current,
                headers=headers or {"User-Agent": USER_AGENT},
                timeout=timeout,
                stream=True,
                allow_redirects=False,
            )
            if resp.status_code in REDIRECT_STATUS_CODES:
                loc = (resp.headers or {}).get("Location")
                if not loc or hop >= max_redirects:
                    return None, None
                current = urljoin(current, loc)
                continue
            if allow_plain_text and resp.status_code in {404, 410}:
                return current, ""
            if resp.status_code != 200:
                return None, None
            ctype = ((resp.headers or {}).get("Content-Type") or "").lower()
            if allow_plain_text:
                if ctype and "text" not in ctype and "plain" not in ctype and "html" not in ctype:
                    return None, None
            else:
                if "html" not in ctype and "text" not in ctype:
                    return None, None
            chunks = []
            size = 0
            for chunk in resp.iter_content(chunk_size=16384):
                if deadline is not None and time.monotonic() >= deadline:
                    return None, None
                if not chunk:
                    continue
                chunks.append(chunk)
                size += len(chunk)
                if size >= max_bytes:
                    break
            body = b"".join(chunks)[:max_bytes].decode(resp.encoding or "utf-8", errors="replace")
            return current, body
        except Exception:
            return None, None
        finally:
            if resp is not None and hasattr(resp, "close"):
                try:
                    resp.close()
                except Exception:
                    pass
    return None, None


def _parse_int_count(raw):
    """A range may stand for its midpoint only if both ends target the same role."""
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    text = str(raw).replace(",", "").strip()
    match = re.fullmatch(r"(\d{1,7})(?:\s*(?:[-–—]|to)\s*(\d{1,7})|(\+))?", text, re.I)
    if not match:
        return None
    lo, hi = int(match[1]), int(match[2] or match[1])
    if not 1 <= lo <= hi <= 5_000_000 or (lo < 30 <= hi) or (lo < 30 and match[3]):
        return None
    return round((lo + hi) / 2)


def extract_headcount_from_text(text):
    """Extract high-precision explicit company headcount from visible text or meta descriptions."""
    if not text:
        return None
    norm = re.sub(
        r"\b[\d,]+\s*(?:[-–—]|to)\s*[\d,]+\b",
        lambda m: str(_parse_int_count(m[0]) or "unspecified"),
        text.replace("\u00a0", " "), flags=re.I,
    )
    for pat in _HEADCOUNT_PATTERNS:
        for m in pat.finditer(norm):
            prev_ctx = norm[max(0, m.start() - 45) : m.start()]
            if _HEADCOUNT_PREV_REJECT_RE.search(prev_ctx):
                continue
            next_ctx = norm[m.end() : m.end() + 35]
            if _HEADCOUNT_NEXT_REJECT_RE.search(next_ctx):
                continue
            val = int(m[1].replace(",", ""))
            if val < 30 and (re.search(r"(?:over|more than|at least)\s*$", norm[max(0, m.start(1)-16):m.start(1)], re.I)
                             or norm[m.end(1):].lstrip().startswith("+")):
                continue
            if 1 <= val <= 5_000_000:
                return val
    return None


def _is_org_type(raw_type):
    types = raw_type if isinstance(raw_type, list) else [raw_type]
    for t in types:
        low = str(t or "").lower()
        if any(k in low for k in _ORG_TYPE_KEYWORDS):
            return True
    return False


def _is_person_type(raw_type):
    types = raw_type if isinstance(raw_type, list) else [raw_type]
    return any(str(t or "").lower().endswith("person") for t in types)


def _extract_person_from_jsonld(item, default_title=None, company_name="", domain=""):
    brand_tokens = _company_brand_tokens(company_name, domain)
    if isinstance(item, str):
        nm = item.strip()
        cleaned_default = _clean_title(default_title)
        if _looks_like_person_name(nm, brand_tokens=brand_tokens) and cleaned_default:
            return {
                "name": nm,
                "title": cleaned_default,
                "email": None,
                "email_status": "unknown",
                "linkedin_url": None,
                "provider": "jsonld",
            }
        return None
    if not isinstance(item, dict):
        return None
    name = str(item.get("name") or "").strip()
    if not _looks_like_person_name(name, brand_tokens=brand_tokens):
        return None
    raw_title = item.get("jobTitle") or default_title or ""
    if isinstance(raw_title, list):
        raw_title = str(raw_title[0]) if raw_title else ""
    title = _clean_title(raw_title)
    if not title or _is_foreign_company_title(title, company_name=company_name, domain=domain):
        return None
    if default_title == "Founder" and role_category(title) != "founder":
        title = "Founder & " + title
    if role_category(title) == "other":
        return None
    email = _clean_email(item.get("email"))
    if email and (is_boilerplate_email(email) or (domain and not _matches_company_email_domain(email.split("@", 1)[1], domain))):
        email = ""
    same_as = item.get("sameAs") or []
    if isinstance(same_as, str):
        same_as = [same_as]
    li = None
    for s in same_as:
        cleaned = _clean_linkedin(str(s))
        if cleaned and "/in/" in cleaned:
            li = cleaned
            break
    return {
        "name": name,
        "title": title,
        "email": email or None,
        "email_status": "unverified" if email else "unknown",
        "linkedin_url": li,
        "provider": "jsonld",
    }


def parse_jsonld_and_meta(html, company_name="", domain=""):
    """Parse schema.org JSON-LD Organization/Person nodes and meta descriptions."""
    out = {
        "employee_count": None,
        "emails": [],
        "company_linkedin_url": None,
        "company_linkedin_urls": [],
        "people": [],
        "meta_text": "",
    }
    if not html:
        return out
    soup = BeautifulSoup(html, "html.parser")
    meta_parts = []
    for attrs in ({"name": "description"}, {"property": "og:description"}):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            meta_parts.append(str(tag["content"]).strip())
    out["meta_text"] = "\n".join(meta_parts)

    seen_emails = set()

    def _add_email(raw):
        em = _clean_email(raw)
        if not em or is_boilerplate_email(em) or em in seen_emails:
            return
        if domain and not _matches_company_email_domain(em.split("@", 1)[1], domain):
            return
        seen_emails.add(em)
        out["emails"].append(em)

    def _walk(node, depth=0):
        if depth > 5:
            return
        if isinstance(node, list):
            for el in node:
                _walk(el, depth + 1)
            return
        if not isinstance(node, dict):
            return
        if "@graph" in node:
            _walk(node["@graph"], depth + 1)

        raw_type = node.get("@type")
        if _is_org_type(raw_type):
            site = str(node.get("url") or "")
            if domain and site.startswith(("http://", "https://")) and not _is_same_or_subdomain(company_domain(site), domain):
                return
            if out["employee_count"] is None and "numberOfEmployees" in node:
                ne = node["numberOfEmployees"]
                if isinstance(ne, dict):
                    if ne.get("value") is not None:
                        out["employee_count"] = _parse_int_count(ne.get("value"))
                    elif ne.get("minValue") is not None and ne.get("maxValue") is not None:
                        lo = _parse_int_count(ne.get("minValue"))
                        hi = _parse_int_count(ne.get("maxValue"))
                        if lo and hi:
                            out["employee_count"] = _parse_int_count(f"{lo}-{hi}")
                else:
                    out["employee_count"] = _parse_int_count(ne)

            if node.get("email"):
                _add_email(node["email"])

            cps = node.get("contactPoint") or []
            if isinstance(cps, dict):
                cps = [cps]
            for cp in cps:
                if not isinstance(cp, dict):
                    continue
                ctype = str(cp.get("contactType") or "").lower()
                if any(k in ctype for k in _CONTACT_POINT_SKIP_TYPES):
                    continue
                if cp.get("email"):
                    _add_email(cp["email"])

            same_as = node.get("sameAs") or []
            if isinstance(same_as, str):
                same_as = [same_as]
            for s in same_as:
                li = _clean_linkedin(str(s))
                if li and "/company/" in li:
                    if li not in out["company_linkedin_urls"]:
                        out["company_linkedin_urls"].append(li)
                    if not out["company_linkedin_url"]:
                        out["company_linkedin_url"] = li

            for key, default_title in (("founder", "Founder"), ("founders", "Founder")):
                val = node.get(key)
                if not val:
                    continue
                for item in (val if isinstance(val, list) else [val]):
                    person = _extract_person_from_jsonld(
                        item, default_title=default_title, company_name=company_name, domain=domain
                    )
                    if person:
                        out["people"].append(person)

            for key in ("employee", "employees", "member", "members"):
                val = node.get(key)
                if not val:
                    continue
                for item in (val if isinstance(val, list) else [val]):
                    person = _extract_person_from_jsonld(
                        item, company_name=company_name, domain=domain
                    )
                    if person:
                        out["people"].append(person)

        elif _is_person_type(raw_type):
            person = _extract_person_from_jsonld(node, company_name=company_name, domain=domain)
            if person:
                out["people"].append(person)

    for script in soup.find_all("script"):
        stype = str(script.get("type") or "").lower()
        if "application/ld+json" not in stype:
            continue
        raw_json = script.string or script.get_text() or ""
        if not raw_json.strip():
            continue
        try:
            parsed = json.loads(raw_json)
        except Exception:
            continue
        _walk(parsed)

    return out


def extract_site_people(html, domain="", company_name="", deadline=None):
    """Extract high-precision founder/exec/recruiter/HR cards from a company webpage."""
    if not html:
        return []
    brand_tokens = _company_brand_tokens(company_name, domain)
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()

    by_name = {}

    def _save(person):
        key = person["name"].lower()
        prev = by_name.get(key)
        if not prev:
            by_name[key] = person
            return
        if not prev.get("email") and person.get("email"):
            prev["email"] = person["email"]
            prev["email_status"] = person["email_status"]
        if not prev.get("linkedin_url") and person.get("linkedin_url"):
            prev["linkedin_url"] = person["linkedin_url"]
        if len(person.get("title") or "") > len(prev.get("title") or ""):
            prev["title"] = person["title"]

    # 1. Card-like containers (single person card: <= 1 /in/ link, concise text).
    for el in soup.find_all(["article", "li", "figure", "div", "tr"]):
        if deadline is not None and time.monotonic() >= deadline:
            break
        text = el.get_text("\n", strip=True)
        if not (10 <= len(text) <= 320):
            continue
        if _CARD_FOOTER_REJECT_RE.search(text):
            continue
        if len(el.find_all(["h2", "h3", "h4"])) > 2:
            continue
        in_links = []
        seen_li = set()
        emails = []
        seen_em = set()
        for a in el.find_all("a", href=True):
            href = str(a["href"]).strip()
            if "linkedin.com/in/" in href.lower():
                li = _clean_linkedin(href)
                if li and li not in seen_li:
                    seen_li.add(li)
                    in_links.append(li)
            elif href.lower().startswith("mailto:"):
                em = _clean_email(href)
                if (
                    em
                    and not is_boilerplate_email(em)
                    and not is_generic_email(em)
                    and _matches_company_email_domain(em.split("@", 1)[1], domain)
                    and em not in seen_em
                ):
                    seen_em.add(em)
                    emails.append(em)
        if len(in_links) > 1 or len(emails) > 1:
            continue

        lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
        if not (1 <= len(lines) <= 8):
            continue

        title_idx = None
        matched_title = None
        for idx, ln in enumerate(lines):
            if len(ln) > 90 or "http" in ln.lower() or "@" in ln:
                continue
            if role_category(ln) != "other":
                title_idx = idx
                matched_title = ln
                break
        if matched_title is None:
            continue

        name = None
        raw_title = matched_title
        parts = re.split(r"\s*(?:[—–|:]|\s-\s|,\s)\s*", matched_title, maxsplit=1)
        if len(parts) == 2:
            left, right = parts[0].strip(), parts[1].strip()
            if _looks_like_person_name(left, brand_tokens=brand_tokens) and role_category(right) != "other":
                name, raw_title = left, right
            elif _looks_like_person_name(right, brand_tokens=brand_tokens) and role_category(left) != "other":
                name, raw_title = right, left

        if not name:
            for h in el.find_all(["h2", "h3", "h4", "h5", "strong", "b"]):
                cand = re.sub(r"\s+", " ", h.get_text(" ", strip=True)).strip()
                if _looks_like_person_name(cand, brand_tokens=brand_tokens):
                    name = cand
                    break

        if not name and title_idx is not None and title_idx > 0:
            prev_ln = lines[title_idx - 1]
            if _looks_like_person_name(prev_ln, brand_tokens=brand_tokens):
                name = prev_ln

        if not name:
            continue

        clean_title = _clean_title(raw_title)
        if not clean_title or _is_foreign_company_title(clean_title, company_name=company_name, domain=domain):
            continue

        if not emails:
            card_deobf = _deobfuscate_line(text)
            for raw_em in _EMAIL_RE.findall(card_deobf):
                em = _clean_email(raw_em)
                if (
                    em
                    and not is_boilerplate_email(em)
                    and not is_generic_email(em)
                    and _matches_company_email_domain(em.split("@", 1)[1], domain)
                ):
                    emails.append(em)
                    break

        email = emails[0] if len(emails) == 1 else None
        li = in_links[0] if len(in_links) == 1 else None
        _save({
            "name": name,
            "title": clean_title,
            "email": email,
            "email_status": "unverified" if email else "unknown",
            "linkedin_url": li,
            "provider": "site_crawl",
        })

    # 2. Inline lines like "Geschäftsführer: Max Mustermann" or "Founder & CEO: Priya Nair".
    full_text = soup.get_text("\n", strip=True)
    for ln in full_text.splitlines():
        if deadline is not None and time.monotonic() >= deadline:
            break
        if len(ln) > 160 or _EXCLUDED_ROLE_RE.search(ln):
            continue
        m = _INLINE_ROLE_NAME_RE.search(ln)
        if not m:
            continue
        cand_name = re.sub(r"\s+", " ", m.group(1)).strip()
        if not _looks_like_person_name(cand_name, brand_tokens=brand_tokens):
            continue
        label = _clean_title(m.group(0).split(":", 1)[0].split("–", 1)[0].split("—", 1)[0])
        if not label or _is_foreign_company_title(label, company_name=company_name, domain=domain):
            continue
        _save({
            "name": cand_name,
            "title": label,
            "email": None,
            "email_status": "unknown",
            "linkedin_url": None,
            "provider": "site_crawl",
        })

    return list(by_name.values())


def discover_site_pages(homepage_html, root_url, domain, max_pages=MAX_PAGES_PER_DOMAIN):
    """Discover up to max_pages-1 priority internal pages from homepage <a> tags."""
    if max_pages <= 1:
        return []
    parsed_root = urlparse(root_url)
    root_host = parsed_root.hostname or domain
    seen = {
        (
            _host_without_www(root_host),
            parsed_root.path.rstrip("/") or "/",
        )
    }
    tier1, tier2, tier3 = [], [], []

    if homepage_html:
        soup = BeautifulSoup(homepage_html, "html.parser")
        for a in soup.find_all("a", href=True):
            raw_href = str(a["href"]).strip()
            if not raw_href or raw_href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            try:
                p = urlparse(urljoin(root_url, raw_href))
            except ValueError:
                continue
            if p.scheme.lower() not in {"http", "https"}:
                continue
            if not (_is_same_or_subdomain(p.hostname, domain) or _is_same_or_subdomain(p.hostname, root_host)):
                continue
            path = (p.path or "/").rstrip("/") or "/"
            if any(path.lower().endswith(ext) for ext in _SKIP_LINK_EXTS):
                continue
            if _SKIP_DISCOVERY_PATH_RE.search(path):
                continue
            key = (_host_without_www(p.hostname), path)
            if key in seen:
                continue
            anchor = a.get_text(" ", strip=True)[:80]
            probe = f"{path} {anchor}"
            clean_url = urlunparse((p.scheme, p.netloc, path, "", "", ""))
            if _DISCOVERY_TIER1_RE.search(probe):
                seen.add(key)
                tier1.append(clean_url)
            elif _DISCOVERY_TIER2_RE.search(probe):
                seen.add(key)
                tier2.append(clean_url)
            elif _DISCOVERY_TIER3_RE.search(probe):
                seen.add(key)
                tier3.append(clean_url)

    ordered = tier1 + tier2 + tier3
    fallback_paths = list(STATIC_SITE_PATHS)
    loc_m = _LOCALE_PREFIX_RE.match(parsed_root.path or "")
    if loc_m:
        prefix = f"/{loc_m.group(1)}"
        fallback_paths = [f"{prefix}{p}" for p in STATIC_SITE_PATHS] + fallback_paths
    for path in fallback_paths:
        if len(ordered) >= max_pages - 1:
            break
        key = (_host_without_www(root_host), path.rstrip("/"))
        if key not in seen:
            seen.add(key)
            ordered.append(urljoin(root_url, path))
    return ordered[: max_pages - 1]


def detect_mail_provider(mx_hosts):
    """Identify mail provider from MX hostnames without extra network calls."""
    if not mx_hosts:
        return None
    joined = " ".join(h.lower().rstrip(".") for h in mx_hosts)
    if "google.com" in joined or "googlemail.com" in joined:
        return "Google Workspace"
    if "protection.outlook.com" in joined or "outlook.com" in joined:
        return "Microsoft 365"
    if any(z in joined for z in ("zoho.com", "zoho.in", "zoho.eu", "zoho.com.au", "zoho.jp")):
        return "Zoho"
    if "protonmail.ch" in joined or "proton.me" in joined:
        return "Proton"
    if "messagingengine.com" in joined or "fastmail.com" in joined:
        return "Fastmail"
    if "mimecast.com" in joined:
        return "Mimecast"
    if "pphosted.com" in joined or "proofpoint.com" in joined:
        return "Proofpoint"
    return "custom"


def _query_mx_once(domain, s):
    resp = _request_with_retry(
        "get",
        "https://dns.google/resolve",
        session=s,
        max_retries=2,
        base_delay=0.4,
        params={"name": domain, "type": "MX"},
        timeout=(CONNECT_TIMEOUT, 6),
        stream=isinstance(s, requests.Session),
    )
    if resp.status_code != 200:
        if isinstance(resp, requests.Response):
            resp.close()
        return None, None, []
    data = _read_bounded_json(resp, MAX_DOH_BYTES)
    if not isinstance(data, dict):
        return None, None, []
    status = data.get("Status")
    if status == 3:
        return False, None, []
    answers = [a for a in (data.get("Answer") or []) if a.get("type") == 15]
    if not answers:
        return (False if status == 0 else None), None, []
    hosts = []
    for a in answers:
        parts = str(a.get("data", "")).strip().split()
        if len(parts) >= 2 and parts[1] != ".":
            hosts.append(parts[1].rstrip(".").lower())
    if not hosts:
        return False, None, []
    return True, detect_mail_provider(hosts), hosts


def check_mx_details(domain, session=None):
    """Only an MX record for the requested mail host is evidence for that host."""
    try:
        return _query_mx_once(domain, session or requests)
    except Exception:
        return None, None, []


def check_mx(domain, session=None):
    """Check MX records via DNS-over-HTTPS (returns True, False, or None on error)."""
    return check_mx_details(domain, session=session)[0]


_DEFAULT_CHECK_MX = check_mx


def _load_robots(base_url, session, safe_hosts=None, deadline=None, domain=None):
    rp = RobotFileParser()
    robots_url = urljoin(base_url, "/robots.txt")
    _, body = _safe_get(
        session,
        robots_url,
        timeout=(CONNECT_TIMEOUT, 5),
        max_bytes=MAX_ROBOTS_BYTES,
        safe_hosts=safe_hosts,
        allow_plain_text=True,
        deadline=deadline,
        domain=domain,
    )
    if body:
        rp.parse(body.splitlines())
        return rp
    # A missing file is allowed. Denials, timeouts and server errors defer the crawl.
    if body is None:
        rp.disallow_all = True
    else:
        rp.allow_all = True
    return rp


def _pick_best_company_linkedin(urls, company_name="", domain=""):
    if not urls:
        return None
    brand_tokens = _company_brand_tokens(company_name, domain)
    brand_compact = re.sub(r"[^a-z0-9]", "", _brand_label(domain).lower())

    def _score(li):
        slug = li.rstrip("/").rsplit("/", 1)[-1].lower()
        slug_compact = re.sub(r"[^a-z0-9]", "", slug)
        exact = int(bool(brand_compact and slug_compact == brand_compact))
        contains_brand = int(bool(brand_compact and len(brand_compact) >= 4 and brand_compact in slug_compact))
        token_hits = sum(1 for tok in brand_tokens if len(tok) >= 4 and tok in slug_compact)
        return (exact, contains_brand, token_hits, -len(slug))

    return max(urls, key=_score)


def _detect_spa(html):
    if not html or not _SPA_MARKER_RE.search(html):
        return False
    text, _, _ = _html_to_text_and_links(html)
    return len(re.sub(r"\s+", " ", text).strip()) < 250


def _wikidata_time_tuple(snak):
    try:
        t = snak["datavalue"]["value"]["time"]
        m = re.match(r"^[+\-]?(\d{4})-(\d{2})-(\d{2})", str(t))
        if m:
            return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except Exception:
        pass
    return (0, 0, 0)


def _wikidata_url_matches_domain(raw_url, domain, entity_label="", company_name=""):
    val = str(raw_url or "").strip()
    if not val:
        return False, False
    if not val.startswith(("http://", "https://")):
        val = f"https://{val}"
    try:
        p856_host = (urlparse(val).hostname or "").strip().lower().rstrip(".")
    except Exception:
        return False, False
    if not p856_host or "." not in p856_host:
        return False, False
    if _is_same_or_subdomain(p856_host, domain):
        return True, _host_without_www(p856_host) == _host_without_www(domain)
    eb = _brand_label(p856_host)
    cb = _brand_label(domain)
    if eb and cb and len(cb) >= 5 and eb == cb:
        label_words = {w for w in re.split(r"[^a-z0-9]+", (entity_label or "").lower()) if len(w) >= 3}
        comp_words = _company_brand_tokens(company_name, domain)
        if label_words and comp_words and (label_words & comp_words):
            return True, False
    return False, False


def _wikidata_entity_claims(claims, prop):
    return [st for st in (claims.get(prop) or []) if st.get("rank") != "deprecated"]


def _wikidata_best_headcount(claims):
    best = None
    for st in _wikidata_entity_claims(claims, "P1128"):
        try:
            dv = st["mainsnak"]["datavalue"]["value"]
            raw_amount = str(dv.get("amount", "")).lstrip("+")
            count = int(float(raw_amount))
        except Exception:
            continue
        if not (1 <= count <= 5_000_000):
            continue
        quals = st.get("qualifiers") or {}
        has_end = bool(quals.get("P582"))
        pit = max((_wikidata_time_tuple(q) for q in quals.get("P585") or ()), default=(0, 0, 0))
        rank_score = 2 if st.get("rank") == "preferred" else 1
        key = (rank_score, int(not has_end), pit)
        if best is None or key > best[0]:
            best = (key, count)
    return best[1] if best else None


def _wikidata_best_linkedin(claims):
    ranked = sorted(
        _wikidata_entity_claims(claims, "P4264"),
        key=lambda st: 2 if st.get("rank") == "preferred" else 1,
        reverse=True,
    )
    for st in ranked:
        try:
            val = str(st["mainsnak"]["datavalue"]["value"]).strip()
        except Exception:
            continue
        if not val:
            continue
        if val.startswith(("http://", "https://")):
            li = _clean_linkedin(val)
        else:
            li = _clean_linkedin(f"https://www.linkedin.com/company/{val.strip('/')}")
        if li and "/company/" in li:
            return li
    return None


def _wikidata_person_qids(claims, prop, skip_ended=False):
    items = []
    for st in _wikidata_entity_claims(claims, prop):
        quals = st.get("qualifiers") or {}
        if skip_ended and quals.get("P582"):
            continue
        try:
            qid = st["mainsnak"]["datavalue"]["value"]["id"]
        except Exception:
            continue
        if not qid or not str(qid).startswith("Q"):
            continue
        rank_score = 2 if st.get("rank") == "preferred" else 1
        start = max((_wikidata_time_tuple(q) for q in quals.get("P580") or ()), default=(0, 0, 0))
        items.append((rank_score, start, str(qid)))
    items.sort(reverse=True)
    seen = set()
    out = []
    for _, _, qid in items:
        if qid not in seen:
            seen.add(qid)
            out.append(qid)
    return out[:4]


def fetch_wikidata_company(domain, company_name="", session=None):
    """Query Wikidata (CC0, no key) with strict P856 official-website domain verification."""
    empty = {
        "qid": None,
        "employee_count": None,
        "company_linkedin_url": None,
        "people": [],
    }
    if not domain:
        return empty
    s = session or requests.Session()
    headers = {"User-Agent": USER_AGENT}
    brand = _brand_label(domain)
    queries = []
    for raw_q in (company_name, brand):
        q = re.sub(r"\s+", " ", str(raw_q or "")).strip()
        if len(q) >= 2 and q.lower() not in {x.lower() for x in queries}:
            queries.append(q)
    if not queries:
        return empty

    brand_tokens = _company_brand_tokens(company_name, domain)
    for query in queries:
        try:
            sr = _request_with_retry(
                "get",
                WIKIDATA_API_URL,
                session=s,
                max_retries=1,
                base_delay=0.5,
                headers=headers,
                params={
                    "action": "wbsearchentities",
                    "search": query,
                    "language": "en",
                    "type": "item",
                    "limit": 6,
                    "format": "json",
                },
                timeout=(CONNECT_TIMEOUT, 8),
                stream=isinstance(s, requests.Session),
            )
            if sr.status_code != 200:
                if isinstance(sr, requests.Response):
                    sr.close()
                continue
            sr_data = _read_bounded_json(sr, MAX_WIKIDATA_BYTES)
            hits = (sr_data if isinstance(sr_data, dict) else {}).get("search") or []
        except Exception:
            continue

        qids = [h["id"] for h in hits if h.get("id") and str(h["id"]).startswith("Q")]
        if not qids:
            continue
        try:
            er = _request_with_retry(
                "get",
                WIKIDATA_API_URL,
                session=s,
                max_retries=1,
                base_delay=0.5,
                headers=headers,
                params={
                    "action": "wbgetentities",
                    "ids": "|".join(qids[:6]),
                    "props": "claims|labels|descriptions",
                    "languages": "en",
                    "format": "json",
                },
                timeout=(CONNECT_TIMEOUT, 8),
                stream=isinstance(s, requests.Session),
            )
            if er.status_code != 200:
                if isinstance(er, requests.Response):
                    er.close()
                continue
            er_data = _read_bounded_json(er, MAX_WIKIDATA_BYTES)
            entities = (er_data if isinstance(er_data, dict) else {}).get("entities") or {}
        except Exception:
            continue

        verified = []
        for idx, qid in enumerate(qids[:6]):
            ent = entities.get(qid) or {}
            claims = ent.get("claims") or {}
            label = ((ent.get("labels") or {}).get("en") or {}).get("value") or ""
            desc = ((ent.get("descriptions") or {}).get("en") or {}).get("value") or ""
            p856_claims = _wikidata_entity_claims(claims, "P856")
            if not p856_claims:
                continue
            matched = False
            exact_host = False
            for st in p856_claims:
                try:
                    raw_url = st["mainsnak"]["datavalue"]["value"]
                except Exception:
                    continue
                ok, is_exact = _wikidata_url_matches_domain(raw_url, domain, label, company_name)
                if ok:
                    matched = True
                    exact_host = exact_host or is_exact
            if not matched:
                continue
            has_org_signal = any(claims.get(p) for p in ("P1128", "P169", "P112", "P4264"))
            if _WIKIDATA_NON_ORG_DESC_RE.search(desc) and not has_org_signal:
                continue
            verified.append(((int(has_org_signal), int(exact_host), -idx), qid, claims))

        if not verified:
            continue

        verified.sort(reverse=True)
        _, chosen_qid, chosen_claims = verified[0]
        emp_count = _wikidata_best_headcount(chosen_claims)
        company_li = _wikidata_best_linkedin(chosen_claims)
        ceo_qids = _wikidata_person_qids(chosen_claims, "P169", skip_ended=True)
        # Skip historical founders when a current CEO exists or company has >=30 employees.
        if ceo_qids or (emp_count is not None and emp_count >= 30):
            founder_qids = []
        else:
            founder_qids = _wikidata_person_qids(chosen_claims, "P112", skip_ended=False)
        person_qids = list(dict.fromkeys(founder_qids + ceo_qids))

        people = []
        if person_qids:
            labels = {}
            deceased = set()
            try:
                pr = _request_with_retry(
                    "get",
                    WIKIDATA_API_URL,
                    session=s,
                    max_retries=1,
                    base_delay=0.5,
                    headers=headers,
                    params={
                        "action": "wbgetentities",
                        "ids": "|".join(person_qids),
                        "props": "labels|claims",
                        "languages": "en",
                        "format": "json",
                    },
                    timeout=(CONNECT_TIMEOUT, 8),
                    stream=isinstance(s, requests.Session),
                )
                if pr.status_code == 200:
                    pr_data = _read_bounded_json(pr, MAX_WIKIDATA_BYTES)
                    p_ents = (pr_data if isinstance(pr_data, dict) else {}).get("entities") or {}
                    for pq in person_qids:
                        p_ent = p_ents.get(pq) or {}
                        p_claims = p_ent.get("claims") or {}
                        if _wikidata_entity_claims(p_claims, "P570"):
                            deceased.add(pq)
                            continue
                        lbl = ((p_ent.get("labels") or {}).get("en") or {}).get("value")
                        if lbl:
                            labels[pq] = lbl.strip()
                elif isinstance(pr, requests.Response):
                    pr.close()
            except Exception:
                labels = {}

            founder_set = set(founder_qids)
            ceo_set = set(ceo_qids)
            for pq in person_qids:
                if pq in deceased:
                    continue
                nm = labels.get(pq)
                if not nm or not _looks_like_person_name(nm, brand_tokens=brand_tokens):
                    continue
                if pq in founder_set and pq in ceo_set:
                    title = "Founder & Chief Executive Officer"
                elif pq in founder_set:
                    title = "Founder"
                else:
                    title = "Chief Executive Officer"
                people.append({
                    "name": nm,
                    "title": title,
                    "email": None,
                    "email_status": "unknown",
                    "linkedin_url": None,
                    "provider": "wikidata",
                })

        return {
            "qid": chosen_qid,
            "employee_count": emp_count,
            "company_linkedin_url": company_li,
            "people": people,
        }

    return empty


def crawl_company_site(
    domain,
    website,
    session=None,
    company_name="",
    deadline_sec=DEFAULT_CRAWL_DEADLINE_SEC,
):
    """Fetch up to 8 public company pages (SSRF-safe, robots.txt-compliant, bounded deadline)."""
    deadline = time.monotonic() + float(deadline_sec) if deadline_sec and deadline_sec > 0 else None
    owns_session = session is None
    s = _configure_crawl_session(session if session is not None else requests.Session())
    try:
        base = website if (website or "").startswith(("http://", "https://")) else f"https://{domain}"
        safe_hosts = {}
        if not is_safe_public_url(base, resolve_dns=True, cache=safe_hosts):
            return {
                "emails": [],
                "company_linkedin_url": None,
                "person_linkedin_urls": [],
                "people": [],
                "employee_count": None,
                "headcount_source": None,
                "pages_fetched": 0,
                "spa_likely": False,
            }

        parsed = urlparse(base)
        root = f"{parsed.scheme}://{parsed.netloc}"
        robot_cache = {}
        spa_likely = False

        emails = []
        seen_emails = set()
        company_lis = []
        seen_company_li = set()
        jsonld_company_lis = []
        person_lis = []
        seen_person_li = set()
        people_by_name = {}
        jsonld_headcount = None
        site_text_headcount = None
        pages_fetched = 0

        def _add_company_li(raw_li, from_jsonld=False):
            li = _clean_linkedin(raw_li)
            if not li or "/company/" not in li:
                return
            if li not in seen_company_li:
                seen_company_li.add(li)
                company_lis.append(li)
            if from_jsonld and li not in jsonld_company_lis:
                jsonld_company_lis.append(li)

        def _ingest_page(html, page_url=""):
            nonlocal jsonld_headcount, site_text_headcount
            jld = parse_jsonld_and_meta(html, company_name=company_name, domain=domain)
            if jsonld_headcount is None and jld["employee_count"] is not None:
                jsonld_headcount = jld["employee_count"]
            for li in jld.get("company_linkedin_urls") or ():
                _add_company_li(li, from_jsonld=True)
            for em in jld["emails"]:
                if em not in seen_emails and _matches_company_email_domain(em.split("@", 1)[1], domain):
                    seen_emails.add(em)
                    emails.append(em)
            for person in jld["people"]:
                key = person["name"].lower()
                if key not in people_by_name:
                    people_by_name[key] = person

            path = (urlparse(page_url).path or "/").rstrip("/") or "/"
            if not _SKIP_DISCOVERY_PATH_RE.search(path):
                for person in extract_site_people(
                    html, domain=domain, company_name=company_name, deadline=deadline
                ):
                    key = person["name"].lower()
                    prev = people_by_name.get(key)
                    if not prev:
                        people_by_name[key] = person
                    else:
                        if not prev.get("email") and person.get("email"):
                            prev["email"] = person["email"]
                            prev["email_status"] = person["email_status"]
                        if not prev.get("linkedin_url") and person.get("linkedin_url"):
                            prev["linkedin_url"] = person["linkedin_url"]

            text, mailtos, href_lis = _html_to_text_and_links(html)
            deobf_text = "\n".join(_deobfuscate_line(ln) for ln in text.splitlines() if ln.strip())
            # Only pull site_text headcount from homepage / about / company / careers pages,
            # avoiding prior-employer bios on /people and /leadership.
            if site_text_headcount is None:
                if _HEADCOUNT_ALLOWED_PATH_RE.match(path):
                    hc = extract_headcount_from_text(f"{jld['meta_text']}\n{text}")
                    if hc is not None:
                        site_text_headcount = hc
                elif jld["meta_text"]:
                    hc = extract_headcount_from_text(jld["meta_text"])
                    if hc is not None:
                        site_text_headcount = hc

            for raw in mailtos + _EMAIL_RE.findall(deobf_text):
                em = _clean_email(raw)
                if not em or is_boilerplate_email(em) or em in seen_emails:
                    continue
                if not _matches_company_email_domain(em.split("@", 1)[1], domain):
                    continue
                seen_emails.add(em)
                emails.append(em)

            for raw_li in href_lis + _LINKEDIN_COMPANY_RE.findall(text) + _LINKEDIN_IN_RE.findall(text):
                li = _clean_linkedin(raw_li)
                if not li:
                    continue
                if "/company/" in li:
                    _add_company_li(li)
                elif "/in/" in li and li not in seen_person_li:
                    seen_person_li.add(li)
                    person_lis.append(li)

        home_url, home_html = _safe_get(
            s,
            urljoin(root, "/"),
            safe_hosts=safe_hosts,
            robot_cache=robot_cache,
            deadline=deadline, domain=domain,
        )
        if not home_html and not (parsed.hostname or "").lower().startswith("www."):
            rem = (deadline - time.monotonic()) if deadline is not None else READ_TIMEOUT
            if rem > 1.0:
                www_root = f"{parsed.scheme}://www.{_host_without_www(parsed.hostname or domain)}"
                w_url, w_html = _safe_get(
                    s,
                    urljoin(www_root, "/"),
                    timeout=(min(CONNECT_TIMEOUT, rem), min(READ_TIMEOUT, rem)),
                    safe_hosts=safe_hosts,
                    robot_cache=robot_cache,
                    deadline=deadline, domain=domain,
                )
                if w_html:
                    home_url, home_html, root = w_url, w_html, www_root
        if home_html:
            pages_fetched += 1
            spa_likely = _detect_spa(home_html)
            _ingest_page(home_html, home_url or root)

        def _has_sufficient_signals():
            # A random employee with a mailbox says nothing about a specific opening.
            return classify_size(jsonld_headcount or site_text_headcount)[1] == "founder" and any(
                role_category(p.get("title")) == "founder" and work_email(p.get("email"), domain)
                for p in people_by_name.values()
            )

        discovery_root = home_url or root
        next_urls = discover_site_pages(home_html, discovery_root, domain, max_pages=MAX_PAGES_PER_DOMAIN)
        for target in next_urls:
            if pages_fetched >= MAX_PAGES_PER_DOMAIN:
                break
            if _has_sufficient_signals():
                break
            timeout = (CONNECT_TIMEOUT, READ_TIMEOUT)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    break
                timeout = (min(CONNECT_TIMEOUT, max(1.0, remaining)), min(READ_TIMEOUT, max(1.0, remaining)))
            final_url, page_html = _safe_get(
                s,
                target,
                timeout=timeout,
                safe_hosts=safe_hosts,
                robot_cache=robot_cache,
                deadline=deadline, domain=domain,
            )
            if not page_html:
                continue
            pages_fetched += 1
            _ingest_page(page_html, final_url or target)

        company_li = _pick_best_company_linkedin(
            jsonld_company_lis or company_lis, company_name=company_name, domain=domain
        )

        # Prefer domain emails and recruiting inboxes ahead of generic info/contact emails.
        emails.sort(
            key=lambda e: (
                _is_same_or_subdomain(e.split("@", 1)[1], domain),
                not is_generic_email(e),
                e.split("@", 1)[0] in _RECRUITING_GENERIC_LOCALS,
            ),
            reverse=True,
        )

        if jsonld_headcount is not None:
            emp_count, hc_source = jsonld_headcount, "jsonld"
        elif site_text_headcount is not None:
            emp_count, hc_source = site_text_headcount, "site_text"
        else:
            emp_count, hc_source = None, None

        return {
            "emails": emails[:10],
            "company_linkedin_url": company_li,
            "person_linkedin_urls": person_lis[:8],
            "people": list(people_by_name.values())[:10],
            "employee_count": emp_count,
            "headcount_source": hc_source,
            "pages_fetched": pages_fetched,
            "spa_likely": spa_likely,
        }
    finally:
        if owns_session:
            s.close()


class CreditTracker:
    """Tracks per-provider monthly API credits in Supabase (or in-memory during dry runs)."""

    def __init__(self, db=None, dry_run=False, limits=None, month=None):
        self.db = db
        self.dry_run = dry_run
        self._fixed_month = month
        self._month_seen = self.month
        self.limits = limits or {
            "apollo": float(os.getenv("APOLLO_MONTHLY_LIMIT", "75") or 75),
            "hunter": float(os.getenv("HUNTER_MONTHLY_LIMIT", "50") or 50),
            "snov": float(os.getenv("SNOV_MONTHLY_LIMIT", "50") or 50),
        }
        self.used = {k: 0.0 for k in self.limits}
        self.last_status = {}
        self.run_spend = defaultdict(float)
        self._status_months = {}
        self.available = True

    @property
    def month(self):
        return self._fixed_month or datetime.now(timezone.utc).strftime("%Y-%m")

    def _sync_month(self):
        current = self.month
        if current != self._month_seen:
            self._month_seen = current
            self.used = {k: 0.0 for k in self.limits}
            self.load()
        return current

    def load(self):
        if self.dry_run or self.db is None:
            return
        month = self.month
        self._month_seen = month
        try:
            resp = (
                self.db.table("enrichment_api_usage")
                .select("provider,credits_used,monthly_limit,last_status")
                .eq("month", month)
                .execute()
            )
            for row in resp.data or []:
                prov = row["provider"]
                self.used[prov] = float(row.get("credits_used") or 0)
                if row.get("last_status"):
                    self.last_status[prov] = row["last_status"]
        except Exception as exc:
            self.available = False
            self.last_status["ledger"] = "load_failed"
            print(f"::warning::Paid discovery paused. Could not load enrichment_api_usage ({type(exc).__name__})")

    def remaining(self, provider):
        return max(0.0, self.limits.get(provider, 0.0) - self.used.get(provider, 0.0))

    def can_spend(self, provider, cost=1.0):
        return self.available and 0 < cost <= self.remaining(provider)

    def spend(self, provider, cost=1.0, status="reserved"):
        """Reserve the worst-case charge before a single billable request.

        A lost response may have been charged. Never retry the reservation or
        the paid request, and never reset a shared counter to a local snapshot.
        """
        month = self._sync_month()
        if not self.can_spend(provider, cost):
            if self.available:
                self.last_status[provider] = "budget_exhausted"
            return False
        total = self.used[provider] + cost
        if self.db is not None and not self.dry_run:
            try:
                receipt = self.db.rpc("reserve_enrichment_credit", {
                    "p_provider": provider, "p_month": month,
                    "p_limit": self.limits[provider], "p_cost": cost,
                }).execute().data
                if receipt is None or float(receipt) < 0:
                    self.used[provider] = self.limits[provider]
                    self.last_status[provider] = "budget_exhausted"
                    return False
                total = float(receipt)
                if not cost <= total <= self.limits[provider]:
                    raise ValueError("Unexpected credit receipt")
            except Exception as exc:
                self.available = False
                self.last_status[provider] = "ledger_error"
                print(f"::warning::Paid discovery paused. Credit reservation failed ({type(exc).__name__})")
                return False
        self.used[provider] = total
        self.run_spend[provider] += cost
        self._status_months[provider] = month
        self.last_status[provider] = status
        return True

    def record_status(self, provider, status):
        self.last_status[provider] = status

    def flush_status(self):
        if self.dry_run or self.db is None:
            return
        for provider, status in self.last_status.items():
            if self.run_spend.get(provider):
                month = self._status_months.get(provider, self.month)
                try:
                    self.db.table("enrichment_api_usage").update({
                        "last_status": status,
                    }).eq("provider", provider).eq("month", month).execute()
                except Exception as exc:
                    print(f"::warning::Could not save {provider} status ({type(exc).__name__})")


class ApolloProvider:
    name = "apollo"
    BASE = "https://api.apollo.io/api/v1"

    def __init__(self, api_key, tracker, session=None):
        self.api_key = (api_key or "").strip()
        self.tracker = tracker
        self.session = session or requests.Session()
        self.disabled = not bool(self.api_key)
        self._health_checked = False
        self._last_call_ok = False
        self.last_call_attempted = False
        self.last_call_depts = []
        self.last_call_managers = []

    def _headers(self):
        return {"X-Api-Key": self.api_key, "Content-Type": "application/json"}

    def _disable(self, status):
        self.disabled = True
        self.tracker.record_status(self.name, status)

    def check_health(self):
        if self.disabled or self._health_checked:
            return not self.disabled
        self._health_checked = True
        try:
            resp = _request_with_retry(
                "get",
                f"{self.BASE}/auth/health",
                session=self.session,
                max_retries=1,
                headers=self._headers(),
                timeout=10,
                allow_redirects=False,
            )
            if resp.status_code != 200:
                self._disable(f"http_{resp.status_code}_health")
                return False
            data = resp.json() if resp.content else {}
            if data.get("is_logged_in") is False:
                self._disable("not_logged_in")
                return False
            return True
        except Exception as exc:
            self._disable(f"health_error_{type(exc).__name__}")
            return False

    def _call(self, endpoint, payload, stage, *, paid=True):
        self._last_call_ok = False
        if self.disabled or (paid and not self.tracker.spend(self.name)):
            return {}
        get = endpoint == "organizations/enrich"
        try:
            response = _request_with_retry(
                "get" if get else "post", f"{self.BASE}/{endpoint}",
                session=self.session, headers=self._headers(), timeout=15,
                max_retries=0 if paid else 2, allow_redirects=False,
                **({"params": payload} if get else {"json": payload}),
            )
            if response.status_code != 200:
                if response.status_code in {401, 402, 403, 429}:
                    self.disabled = True
                self.tracker.record_status(self.name, f"http_{response.status_code}_{stage}")
                return {}
            result = response.json()
            self._last_call_ok = True
            self.tracker.record_status(self.name, "ok")
            return result if isinstance(result, dict) else {}
        except (requests.RequestException, ValueError) as exc:
            self.tracker.record_status(self.name, f"{stage}_error_{type(exc).__name__}")
            return {}

    def _reveal(self, domain, *, person_id=None, name=None):
        payload = {"domain": domain, "reveal_personal_emails": False, "reveal_phone_number": False}
        if person_id:
            payload["id"] = person_id
        elif name:
            payload["name"] = name
        else:
            return None
        data = self._call("people/match", payload, "match")
        person = data.get("person") or {}
        if not person or data.get("match_confidence") in {"none", "low"}:
            return None
        if person_id and person.get("id") and person["id"] != person_id:
            return None
        if name and (person.get("name") or "").casefold() != name.casefold():
            return None
        return self._candidate(person, domain)

    @staticmethod
    def _candidate(person, domain):
        # A domain search also includes previous employers. Check current employment.
        employer = (person.get("organization") or {}).get("primary_domain")
        if employer and _host_without_www(employer) != domain:
            return None
        email = work_email(person.get("email"), domain)
        if not email or normalize_email_status(person.get("email_status"), email, None) == "invalid":
            return None
        return {
            "name": person.get("name") or " ".join(filter(None, (
                person.get("first_name"), person.get("last_name"),
            ))) or None,
            "title": person.get("title"), "email": email, "email_status": person.get("email_status"),
            "linkedin_url": person.get("linkedin_url"), "provider": "apollo",
        }

    def enrich(self, domain, target_role, *, departments=(), manager_names=(), reporting_titles=(),
               lookup_company=None, is_fuzzy=False):
        """Use known supervisors first, then at most two role-filtered reveals per domain."""
        self.last_call_attempted = False
        self.last_call_depts = []
        self.last_call_managers = []
        if not self.tracker.can_spend(self.name):
            self.tracker.record_status(self.name, "budget_exhausted")
            return None, None, []
        if not self.check_health():
            return None, None, []
        employee_count = company_li = None
        if lookup_company or (lookup_company is None and target_role == "unknown"):
            org = self._call("organizations/enrich", {"domain": domain}, "org").get("organization") or {}
            if not org.get("primary_domain") or _host_without_www(org["primary_domain"]) == domain:
                employee_count = _parse_int_count(org.get("estimated_num_employees"))
                company_li = org.get("linkedin_url")
        role = classify_size(employee_count)[1] if employee_count else target_role
        if role == "unknown" or self.disabled or not self.tracker.can_spend(self.name):
            return employee_count, company_li, []

        results = []
        attempts = 0
        if role == "hiring_manager":
            for name in manager_names[:2]:
                attempts += 1
                person = self._reveal(domain, name=name)
                if self._last_call_ok:
                    self.last_call_attempted = True
                    self.last_call_managers.append(name)
                if person and role_category(person.get("title")) not in {"recruiter", "hr"}:
                    results.append(person)
        if attempts >= 2 or results or self.disabled or not self.tracker.can_spend(self.name):
            return employee_count, company_li, results

        titles = search_titles(role, departments, reporting_titles)
        response = self._call("mixed_people/api_search", {
            "q_organization_domains_list": [domain], "person_titles": titles,
            "contact_email_status": ["verified"], "per_page": 50,
        }, "search", paid=False)
        search_ok = self._last_call_ok
        candidates = []
        for person in response.get("people") or []:
            employer = (person.get("organization") or {}).get("primary_domain")
            if employer and _host_without_www(employer) != domain:
                continue
            if person.get("has_email") is False or not matches_target(person.get("title"), role, departments):
                continue
            candidates.append(person)

        # Try the most relevant job family first. Avoid buying a second address
        # for a family that the first match already covers.
        covered = set()
        reveal_failed = False
        for person in sorted(candidates, key=lambda p: provider_rank(p, departments, reporting_titles)):
            functions = {d for d in departments if department_match(person.get("title"), [d])}
            if results and (role == "founder" or not functions - covered):
                continue
            match = self._candidate(person, domain)
            if not match:
                if attempts >= 2:
                    break
                if not self.tracker.can_spend(self.name) or self.disabled:
                    reveal_failed = True
                    break
                if not person.get("id"):
                    continue
                attempts += 1
                match = self._reveal(domain, person_id=person["id"])
                if not self._last_call_ok:
                    reveal_failed = True
            if match and matches_target(match.get("title"), role, departments):
                results.append(match)
                covered.update(functions)
        if search_ok and not reveal_failed:
            self.last_call_attempted = True
            if role == "hiring_manager":
                self.last_call_depts = list(departments)
        return employee_count, company_li, results


class HunterProvider:
    name = "hunter"
    BASE = "https://api.hunter.io/v2"

    def __init__(self, api_key, tracker, session=None):
        self.api_key = (api_key or "").strip()
        self.tracker = tracker
        self.session = session or requests.Session()
        self.disabled = not bool(self.api_key)
        self._last_call_ok = False
        self.last_call_attempted = False
        self.last_call_depts = []
        self.last_call_managers = []

    def _lookup(self, endpoint, cost, params):
        self._last_call_ok = False
        if self.disabled or not self.tracker.spend(self.name, cost):
            return {}
        try:
            resp = self.session.get(
                f"{self.BASE}/{endpoint}", params=params, headers={"X-API-KEY": self.api_key},
                timeout=15, allow_redirects=False,
            )
            if resp.status_code != 200:
                if resp.status_code in {401, 402, 403, 429}:
                    self.disabled = True
                self.tracker.record_status(self.name, f"http_{resp.status_code}_{endpoint}")
                return {}
            data = (resp.json() or {}).get("data") or {}
            self._last_call_ok = True
            self.tracker.record_status(self.name, "ok" if data else "ok_empty")
            return data
        except (requests.RequestException, ValueError) as exc:
            self.tracker.record_status(self.name, f"error_{type(exc).__name__}")
            return {}

    def enrich(self, domain, target_role="unknown", *, departments=()):
        self.last_call_attempted = False
        self.last_call_depts = []
        self.last_call_managers = []
        # Avoid premium filters that charge per address. Ten results cost at most
        # one domain-search credit using just department and address type.
        params = {"domain": domain, "limit": 10, "type": "personal"}
        if target_role == "founder":
            params["department"] = "executive"
        elif departments:
            groups = {"management"}
            for d in departments:
                words = set(re.findall(r"[a-z]+", d.lower()))
                groups.update(words & {"sales", "marketing", "operations", "finance", "it", "legal", "design"})
                if words & {"engineering", "software", "data"}:
                    groups.add("it")
            params["department"] = ",".join(sorted(groups))
        data = self._lookup("domain-search", 1.0, params)
        if self._last_call_ok:
            self.last_call_attempted = True
            if target_role == "hiring_manager":
                self.last_call_depts = list(departments)
        out = []
        for item in data.get("emails") or []:
            email = work_email(item.get("value"), domain)
            if not email:
                continue
            out.append({
                "name": " ".join(filter(None, (item.get("first_name"), item.get("last_name")))) or None,
                "title": item.get("position"), "email": email,
                "email_status": (item.get("verification") or {}).get("status"),
                "linkedin_url": item.get("linkedin"), "provider": self.name,
            })
        return out

    def verify_email(self, email):
        """Use a half credit only for a discovered, non-generic work address."""
        cleaned = work_email(email, None)
        if not cleaned:
            return None
        data = self._lookup("email-verifier", 0.5, {"email": cleaned})
        return (data.get("status") or "").strip().lower() or None


class SnovProvider:
    name = "snov"
    BASE = "https://api.snov.io"

    def __init__(self, client_id, client_secret, tracker, session=None):
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self.tracker = tracker
        self.session = session or requests.Session()
        self.disabled = not (self.client_id and self.client_secret)
        self._token = None
        self._last_task_ok = False
        self.last_call_attempted = False
        self.last_call_depts = []
        self.last_call_managers = []

    def _get_token(self):
        if self._token:
            return self._token
        try:
            resp = _request_with_retry(
                "post",
                f"{self.BASE}/v1/oauth/access_token",
                session=self.session,
                max_retries=1,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                timeout=12,
                allow_redirects=False,
            )
            if resp.status_code in (401, 403):
                self.disabled = True
                self.tracker.record_status(self.name, f"http_{resp.status_code}_oauth")
                return None
            if resp.status_code != 200:
                self.tracker.record_status(self.name, f"http_{resp.status_code}_oauth")
                return None
            self._token = (resp.json() or {}).get("access_token")
            if not self._token:
                self.disabled = True
                self.tracker.record_status(self.name, "oauth_empty_token")
            return self._token
        except Exception as exc:
            self.disabled = True
            self.tracker.record_status(self.name, f"oauth_error_{type(exc).__name__}")
            return None

    def _task(self, resource, params, prospect_id=""):
        """Start once, then poll the task on Snov's own origin only."""
        self._last_task_ok = False
        if not self.tracker.spend(self.name):
            return {}
        headers = {"Authorization": f"Bearer {self._token}"}
        base = f"{self.BASE}/v2/domain-search{resource}"
        suffix = f"/{prospect_id}" if prospect_id else ""
        try:
            response = self.session.post(
                f"{base}/start{suffix}", headers=headers, params=params,
                timeout=15, allow_redirects=False,
            )
            if response.status_code not in (200, 201, 202):
                self._error(response.status_code, "start")
                return {}
            body = response.json()
            task = (body.get("meta") or {}).get("task_hash") or body.get("task_hash")
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", str(task or "")):
                self.tracker.record_status(self.name, "missing_task")
                return {}
            for attempt in range(5):
                if attempt:
                    time.sleep(min(2 ** (attempt - 1), 4))
                result = _request_with_retry(
                    "get", f"{base}/result/{task}", session=self.session, max_retries=1,
                    headers=headers, timeout=10, allow_redirects=False,
                )
                if result.status_code == 202:
                    continue
                if result.status_code != 200:
                    self._error(result.status_code, "result")
                    return {}
                data = result.json()
                if data.get("status") == "completed":
                    self._last_task_ok = True
                    self.tracker.record_status(self.name, "ok")
                    return data.get("data") or {}
                if data.get("status") not in {"pending", "queued", "in_progress", "processing"}:
                    self.tracker.record_status(self.name, "failed_task")
                    return {}
            self.tracker.record_status(self.name, "poll_timeout")
        except (requests.RequestException, ValueError) as exc:
            self.tracker.record_status(self.name, f"error_{type(exc).__name__}")
        return {}

    def _error(self, code, stage):
        if code in {401, 402, 403, 429}:
            self.disabled = True
        self.tracker.record_status(self.name, f"http_{code}_{stage}")

    def enrich(self, domain, target_role="unknown", *, departments=(), reporting_titles=()):
        self.last_call_attempted = False
        self.last_call_depts = []
        self.last_call_managers = []
        if self.disabled or not self.tracker.can_spend(self.name) or not self._get_token():
            return None, []
        count = None
        if target_role == "unknown":
            info = self._task("", {"domain": domain})
            count = _parse_int_count(info.get("size") or info.get("company_size") or info.get("employees"))
            target_role = classify_size(count)[1]
        if target_role == "unknown" or self.disabled:
            return count, []
        # The first request finds profiles. Addresses require a separate reveal.
        if not self.tracker.can_spend(self.name, 2):
            self.tracker.record_status(self.name, "budget_exhausted")
            return count, []
        profiles = self._task("/prospects", {
            "domain": domain, "page": 1, "positions[]": search_titles(target_role, departments, reporting_titles)[:10],
        })
        if not self._last_task_ok or not isinstance(profiles, list):
            return count, []
        prefix = f"{self.BASE}/v2/domain-search/prospects/search-emails/start/"
        email_task_failed = False
        found = []
        for profile in sorted(profiles, key=lambda p: provider_rank(p, departments, reporting_titles)):
            if not matches_target(profile.get("position"), target_role, departments):
                continue
            link = str(profile.get("search_emails_start") or "")
            match = re.fullmatch(re.escape(prefix) + r"([a-zA-Z0-9_-]{1,512})", link)
            if not match:
                continue
            result = self._task("/prospects/search-emails", {}, match[1])
            if not self._last_task_ok:
                email_task_failed = True
                break
            for item in result.get("emails", []):
                email = work_email(item.get("email"), domain)
                status = item.get("smtp_status")
                if not email or normalize_email_status(status, email, None) == "invalid":
                    continue
                found = [{
                    "name": " ".join(filter(None, (profile.get("first_name"), profile.get("last_name")))),
                    "title": profile.get("position"), "email": email, "email_status": status,
                    "linkedin_url": _clean_linkedin(profile.get("source_page")), "provider": self.name,
                }]
                break
            break
        if not email_task_failed:
            self.last_call_attempted = True
            if target_role == "hiring_manager":
                self.last_call_depts = list(departments)
        return count, found


def run_smoke_test(summary_out="", session=None):
    """Validate whichever API credentials are set without leaking secrets or spending credits."""
    s = session or requests.Session()
    results = {}

    apollo_key = (os.getenv("APOLLO_API_KEY") or "").strip()
    if not apollo_key:
        results["apollo"] = {"configured": False, "ok": None, "status": "not_configured"}
    else:
        try:
            resp = _request_with_retry(
                "get",
                f"{ApolloProvider.BASE}/auth/health",
                session=s,
                max_retries=1,
                headers={"X-Api-Key": apollo_key},
                timeout=10,
                allow_redirects=False,
            )
            data = resp.json() if (resp.status_code == 200 and resp.content) else {}
            ok = resp.status_code == 200 and data.get("is_logged_in") is not False
            status = "ok" if ok else (
                "not_logged_in" if resp.status_code == 200 else f"http_{resp.status_code}"
            )
            results["apollo"] = {"configured": True, "ok": ok, "status": status}
        except Exception as exc:
            results["apollo"] = {"configured": True, "ok": False, "status": f"error_{type(exc).__name__}"}

    hunter_key = (os.getenv("HUNTER_API_KEY") or "").strip()
    if not hunter_key:
        results["hunter"] = {"configured": False, "ok": None, "status": "not_configured"}
    else:
        try:
            resp = _request_with_retry(
                "get",
                f"{HunterProvider.BASE}/account",
                session=s,
                max_retries=1,
                headers={"X-API-KEY": hunter_key},
                timeout=10,
                allow_redirects=False,
            )
            ok = resp.status_code == 200
            results["hunter"] = {
                "configured": True, "ok": ok, "status": "ok" if ok else f"http_{resp.status_code}",
            }
        except Exception as exc:
            results["hunter"] = {"configured": True, "ok": False, "status": f"error_{type(exc).__name__}"}

    snov_id = (os.getenv("SNOV_CLIENT_ID") or "").strip()
    snov_secret = (os.getenv("SNOV_CLIENT_SECRET") or "").strip()
    if not (snov_id and snov_secret):
        results["snov"] = {"configured": False, "ok": None, "status": "not_configured"}
    else:
        try:
            resp = _request_with_retry(
                "post",
                f"{SnovProvider.BASE}/v1/oauth/access_token",
                session=s,
                max_retries=1,
                data={
                    "grant_type": "client_credentials",
                    "client_id": snov_id,
                    "client_secret": snov_secret,
                },
                timeout=12,
                allow_redirects=False,
            )
            has_tok = resp.status_code == 200 and bool((resp.json() or {}).get("access_token"))
            status = "ok" if has_tok else (
                "oauth_empty_token" if resp.status_code == 200 else f"http_{resp.status_code}"
            )
            results["snov"] = {"configured": True, "ok": has_tok, "status": status}
        except Exception as exc:
            results["snov"] = {"configured": True, "ok": False, "status": f"error_{type(exc).__name__}"}

    all_ok = all(v["ok"] is not False for v in results.values())
    summary = {
        "mode": "smoke_test",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "ok": all_ok,
        "providers": results,
    }
    if summary_out:
        write_summary(summary, summary_out)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return summary


def _save_company(db, row, existing):
    """Compare against the version read at the start, including the manual lock."""
    if existing:
        query = (db.table("company_contacts").update(row).eq("domain", row["domain"])
                 .eq("manual_override", False).eq("updated_at", existing["updated_at"]))
    else:
        query = db.table("company_contacts").upsert(row, on_conflict="domain", ignore_duplicates=True)
    saved = retry_call(query.execute).data
    if saved:
        return saved[0]
    # Another writer won. Use their version for the job decisions too.
    current = retry_call(lambda: db.table("company_contacts").select("*").eq("domain", row["domain"]).execute())
    if not current.data:
        raise RuntimeError("Company disappeared during enrichment")
    return current.data[0]


def _dedupe_job_rows(rows):
    deduped = {}
    for row in rows:
        deduped[(row.get("source_table"), row.get("job_id"))] = row
    return list(deduped.values())


def _save_jobs(db, rows):
    rows = _dedupe_job_rows(rows)
    changed = errors = 0
    for start in range(0, len(rows), 200):
        batch = rows[start:start + 200]
        try:
            receipt = retry_call(lambda: db.rpc("save_job_contacts", {"p_rows": batch}).execute()).data
            if type(receipt) is not int or not 0 <= receipt <= len(batch):
                raise RuntimeError("Unexpected job persistence result")
            changed += receipt
        except Exception as exc:
            errors += 1
            print(f"::error::Failed to save {len(batch)} job contacts ({type(exc).__name__})")
    return changed, errors


def live_jobs(jobs, days=0, today=None):
    """Use the WP sync contract. Legacy offline snapshots may omit sync fields."""
    today = today or datetime.now(timezone.utc).date()
    cutoff = (today - timedelta(days=days)).isoformat() if days > 0 else ""
    day = today.isoformat()
    return [
        job for job in jobs
        if job.get("is_synced", True) is True
        and cutoff <= str(job.get("published_at") or "")[:10] <= day
        and (not job.get("expiry_date") or str(job["expiry_date"])[:10] >= day)
    ]


def load_live_jobs(db, days=0, today=None):
    today = today or datetime.now(timezone.utc).date()

    def _q():
        q = (
            db.table("jobs_uploadable_wp")
            .select("id,source_table,job_id,company_name,company_website,company_description,"
                    "department,published_at,is_synced,expiry_date,title,location,job_url")
            .eq("is_synced", True)
            .order("source_table")
            .order("job_id")
        )
        if days and days > 0:
            cutoff = (today - timedelta(days=days)).isoformat()
            q = q.gte("published_at", cutoff)
        return q

    return live_jobs(_fetch_all_rows(_q), days, today)


def load_existing_company_contacts(db):
    rows = _fetch_all_rows(
        lambda: db.table("company_contacts")
        .select("*")
        .order("domain")
    )
    return {r["domain"]: r for r in rows}


def load_raw_descriptions(db, jobs):
    """Join back to public.jobs / public.jobs_sustain for original_description."""
    by_table = defaultdict(list)
    for j in jobs:
        if j.get("source_table") in {"jobs", "jobs_sustain"} and j.get("job_id") is not None:
            by_table[j["source_table"]].append(j["job_id"])

    out = {}
    for table, ids in by_table.items():
        unique_ids = sorted(set(ids))
        for i in range(0, len(unique_ids), 200):
            chunk = unique_ids[i : i + 200]
            rows = retry_call(lambda: db.table(table).select("id,original_description")
                              .in_("id", chunk).execute()).data
            if rows is None:
                raise RuntimeError("Missing raw job description response")
            for r in rows:
                out[(table, r["id"])] = r.get("original_description") or ""
    return out


def _is_stale(existing, refresh_days, now):
    if not existing:
        return True
    if existing.get("manual_override"):
        return False
    if refresh_days is not None and refresh_days <= 0:
        return True
    enriched_at = existing.get("enriched_at")
    if not enriched_at:
        return True
    try:
        dt = isoparse(str(enriched_at))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (now - dt) >= timedelta(days=refresh_days)
    except ValueError:
        return True


def _is_recent_iso(raw_ts, days, now):
    if not raw_ts or days is None or days <= 0:
        return False
    try:
        dt = isoparse(str(raw_ts))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (now - dt) < timedelta(days=days)
    except ValueError:
        return False


def _should_process_domain(
    existing,
    refresh_days,
    now,
    *,
    only_missing_headcount=False,
    only_missing_contacts=False,
    info=None,
    paid_enabled=False,
    apollo_enabled=None,
):
    if apollo_enabled is None:
        apollo_enabled = paid_enabled
    if existing and existing.get("manual_override"):
        return False
    if only_missing_headcount or only_missing_contacts:
        if not existing:
            return True
        needs_hc = existing.get("employee_count") is None
        needs_contact = not _cached_coverage(info) if info else not existing.get("primary_email")
        if only_missing_headcount and only_missing_contacts:
            return needs_hc or needs_contact
        if only_missing_headcount:
            return needs_hc
        return needs_contact
    if info and existing:
        prior = existing.get("discovery")
        if prior is not None and not _cached_coverage(info):
            if prior.get("version") != 3:
                return True
            if paid_enabled:
                # Domains enriched only in --skip-paid mode become eligible once paid is enabled.
                if not prior.get("paid_attempted_at"):
                    return True
                if classify_size(existing.get("employee_count"))[1] == "hiring_manager":
                    depts = info.get("search_departments", info["departments"])
                    if set(depts) - set(prior.get("paid_departments", [])):
                        return True
                    if apollo_enabled and set(info["manager_names"]) - set(prior.get("paid_manager_names", [])):
                        return True
            else:
                if set(info["departments"]) - set(prior.get("departments", [])):
                    return True
                if set(info["manager_names"]) - set(prior.get("manager_names", [])):
                    return True
    return _is_stale(existing, refresh_days, now)


def _domain_priority_key(item):
    """Spend limited credits where they convert best: named JD -> <30 -> 30-300 -> unknown -> >300."""
    dom, info = item
    existing = info.get("existing") or {}
    bucket = classify_size(existing.get("employee_count"))[0]
    tier = (
        0 if info.get("manager_names") else
        1 if bucket == "startup_lt30" else
        2 if bucket == "mid_30_300" else
        3 if bucket == "unknown" else
        4
    )
    return (tier, -info["jobs_30d"], dom)


def write_summary(summary, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, sort_keys=True, ensure_ascii=False)


def _fetch_free_signals(domain, info, skip_site_crawl=False, skip_wikidata=False):
    """Thread-safe free checks (MX + site crawl + Wikidata) using an isolated Session."""
    errors = []
    mx_valid, mail_provider = None, None
    site_info = {
        "emails": [],
        "company_linkedin_url": None,
        "people": [],
        "employee_count": None,
        "headcount_source": None,
        "spa_likely": False,
        "wikidata_qid": None,
        "departments": sorted(info["departments"]),
    }
    wikidata_info = {"qid": None, "employee_count": None, "company_linkedin_url": None, "people": []}
    session = requests.Session()
    session.trust_env = False
    crawl_session = _configure_crawl_session(requests.Session()) if not skip_site_crawl else None
    try:
        try:
            if check_mx is _DEFAULT_CHECK_MX:
                mx_valid, mail_provider, _ = check_mx_details(domain, session=session)
            else:
                mx_valid = check_mx(domain, session=session)
        except Exception as exc:
            errors.append(f"mx:{type(exc).__name__}")
        if not skip_site_crawl:
            try:
                site_info.update(
                    crawl_company_site(
                        domain,
                        info["company_website"],
                        session=crawl_session,
                        company_name=info.get("company_name", ""),
                    )
                )
            except Exception as exc:
                errors.append(f"crawl:{type(exc).__name__}")
        if not skip_wikidata:
            try:
                wikidata_info = fetch_wikidata_company(
                    domain, company_name=info.get("company_name", ""), session=session
                )
            except Exception as exc:
                errors.append(f"wikidata:{type(exc).__name__}")
    finally:
        session.close()
        if crawl_session is not None:
            crawl_session.close()
    return mx_valid, mail_provider, site_info, wikidata_info, errors


def _apply_email_checks(people, checks):
    if not checks:
        return list(people)
    out = []
    for person in people:
        email = _clean_email(person.get("email"))
        if email in checks and person.get("email_status") != checks[email]:
            out.append({**person, "email_status": checks[email]})
        else:
            out.append(person)
    return out


def _provider_attempt_details(provider, target_role, search_depts, search_managers):
    if hasattr(provider, "last_call_attempted") and isinstance(provider.last_call_attempted, bool):
        if not provider.last_call_attempted:
            return False, (), ()
        return (
            True,
            tuple(getattr(provider, "last_call_depts", ())),
            tuple(getattr(provider, "last_call_managers", ())),
        )
    # Compatibility path for mocked providers driven by tracker.last_status in tests.
    tracker = getattr(provider, "tracker", None)
    if not isinstance(tracker, CreditTracker):
        return False, (), ()
    if tracker.last_status.get(provider.name) not in ("ok", "ok_empty"):
        return False, (), ()
    depts = tuple(search_depts) if target_role == "hiring_manager" else ()
    mgrs = tuple(search_managers[:2]) if target_role == "hiring_manager" and provider.name == "apollo" else ()
    return True, depts, mgrs


def enrich_company(
    domain,
    info,
    apollo,
    hunter,
    snov,
    skip_site_crawl=False,
    session=None,
    *,
    skip_wikidata=False,
    precomputed_mx=None,
    precomputed_site=None,
    precomputed_wikidata=None,
    jd_candidates=None,
    precomputed_errors=None,
    refresh_days=DEFAULT_REFRESH_DAYS,
    now=None,
):
    """Run free checks + JD consensus + Wikidata + credit-gated API waterfall."""
    errors = list(precomputed_errors or [])
    candidates = list(jd_candidates or [])

    if precomputed_mx is not None:
        mx_valid, mail_provider = precomputed_mx
    elif check_mx is _DEFAULT_CHECK_MX:
        mx_valid, mail_provider, _ = check_mx_details(domain, session=session)
    else:
        mx_valid, mail_provider = check_mx(domain, session=session), None

    if precomputed_site is not None:
        site_info = dict(precomputed_site)
        site_info.setdefault("departments", sorted(info["departments"]))
    else:
        site_info = {
            "emails": [],
            "company_linkedin_url": None,
            "people": [],
            "employee_count": None,
            "headcount_source": None,
            "spa_likely": False,
            "departments": sorted(info["departments"]),
        }
        if not skip_site_crawl:
            try:
                site_info.update(
                    crawl_company_site(
                        domain,
                        info["company_website"],
                        session=session,
                        company_name=info.get("company_name", ""),
                    )
                )
            except Exception as exc:
                errors.append(f"crawl:{type(exc).__name__}")

    if precomputed_wikidata is not None:
        wikidata_info = precomputed_wikidata
    elif not skip_wikidata:
        try:
            wikidata_info = fetch_wikidata_company(
                domain, company_name=info.get("company_name", ""), session=session
            )
        except Exception as exc:
            errors.append(f"wikidata:{type(exc).__name__}")
            wikidata_info = {}
    else:
        wikidata_info = {}

    if wikidata_info.get("qid"):
        site_info["wikidata_qid"] = wikidata_info["qid"]
    if wikidata_info.get("company_linkedin_url") and not site_info.get("company_linkedin_url"):
        site_info["company_linkedin_url"] = wikidata_info["company_linkedin_url"]
    if wikidata_info.get("people"):
        candidates.extend(wikidata_info["people"])

    old = info.get("existing") or {}
    if mx_valid is None:
        mx_valid = old.get("mx_valid")
    if not site_info.get("company_linkedin_url"):
        site_info["company_linkedin_url"] = old.get("company_linkedin_url")
    employee_count = site_info.get("employee_count")
    headcount_source = site_info.get("headcount_source")
    if not employee_count:
        for source in ("company_description", "job_description"):
            counts = info.get(source, set())
            if counts and len({classify_size(n)[1] for n in counts}) == 1:
                employee_count, headcount_source = max(counts), source
                break
    if wikidata_info.get("employee_count") is not None and headcount_source in (
        None, "site_text", "company_description", "job_description",
    ):
        employee_count = int(wikidata_info["employee_count"])
        headcount_source = "wikidata"
    if not employee_count or (
        headcount_source == "site_text"
        and old.get("headcount_source") in {"apollo", "jsonld", "wikidata", "snov"}
    ):
        employee_count = old.get("employee_count")
        headcount_source = old.get("headcount_source")
    size_bucket, target_role, is_fuzzy = classify_size(employee_count)

    departments = info.get("search_departments", sorted(info["departments"]))
    manager_names = info.get("manager_names", ())
    reporting_titles = info.get("reporting_titles", ())

    now = now or datetime.now(timezone.utc)
    prior_discovery = old.get("discovery") if isinstance(old.get("discovery"), dict) else {}
    prior_paid_at = prior_discovery.get("paid_attempted_at")
    prior_paid_depts = set(prior_discovery.get("paid_departments") or ())
    prior_paid_managers = set(prior_discovery.get("paid_manager_names") or ())
    paid_cooldown_active = _is_recent_iso(prior_paid_at, refresh_days, now)
    is_hm = target_role == "hiring_manager"
    apollo_ready = bool(apollo and not apollo.disabled)
    new_paid_work = is_hm and (
        bool(set(departments) - prior_paid_depts)
        or (apollo_ready and bool(set(manager_names) - prior_paid_managers))
    )
    paid_allowed = (not paid_cooldown_active) or new_paid_work
    search_depts = (
        [d for d in departments if d not in prior_paid_depts]
        if paid_cooldown_active and new_paid_work
        else departments
    )
    search_managers = (
        [m for m in manager_names if m not in prior_paid_managers]
        if paid_cooldown_active and new_paid_work
        else list(manager_names)
    )
    hunter_snov_allowed = paid_allowed and not (paid_cooldown_active and new_paid_work and not search_depts)

    # A failed verification must make the next provider eligible. Reuse prior
    # verdicts so we never pay twice to verify the same address — and apply them
    # even when Hunter is disabled, --skip-paid is set, or domain MX is not True.
    checks = dict(prior_discovery.get("checks") or {})
    site_people = _apply_email_checks(site_info.get("people") or [], checks)
    candidates = _apply_email_checks(candidates, checks)
    job_managers = _apply_email_checks(info.get("job_managers", ()), checks)
    site_info["people"] = site_people

    email_host_mx_cache = {domain: mx_valid}
    if hunter and not hunter.disabled:
        verify_attempts = 0
        for bucket in (candidates, site_people, job_managers):
            for person in bucket:
                email = work_email(person.get("email"), domain)
                if not email:
                    continue
                if email in checks:
                    person["email_status"] = checks[email]
                    continue
                email_host = email.partition("@")[2]
                if email_host not in email_host_mx_cache:
                    if _matches_company_email_domain(email_host, domain):
                        try:
                            email_host_mx_cache[email_host] = (
                                check_mx_details(email_host, session=session)[0]
                                if check_mx is _DEFAULT_CHECK_MX
                                else check_mx(email_host, session=session)
                            )
                        except Exception:
                            email_host_mx_cache[email_host] = None
                    else:
                        email_host_mx_cache[email_host] = None
                host_mx = email_host_mx_cache[email_host]
                if host_mx is not True:
                    continue
                if (candidate_status(person, email_host, host_mx) != "mx_valid"
                        or not matches_target(person.get("title"), target_role, departments)):
                    continue
                if verify_attempts >= MAX_HUNTER_VERIFICATIONS_PER_DOMAIN:
                    continue
                verify_attempts += 1
                verdict = hunter.verify_email(email)
                if verdict:
                    checks[email] = verdict
                    person["email_status"] = verdict

    def _has_direct():
        if (target_role == "hiring_manager" and info.get("all_jobs_have_manager") and mx_valid is True
                and all(candidate_status(c, domain, mx_valid) in {"verified", "mx_valid"}
                        for c in job_managers)):
            return True
        people = candidates + site_people
        return any(
            matches_target(c.get("title"), target_role, departments)
            and work_email(c.get("email"), domain)
            and candidate_status(c, domain, mx_valid) in {"verified", "mx_valid"}
            for c in people
        )

    paid_attempted = False
    attempted_depts = set()
    attempted_managers = set()
    if paid_allowed and not _has_direct() and apollo and not apollo.disabled:
        try:
            emp, ap_li, ap_cands = apollo.enrich(
                domain, target_role, departments=search_depts, manager_names=search_managers,
                reporting_titles=reporting_titles,
                lookup_company=employee_count is None or headcount_source == "site_text",
            )
            if _parse_int_count(emp):
                employee_count = _parse_int_count(emp)
                headcount_source = "apollo"
            ap_role = classify_size(employee_count)[1]
            ok, d_used, m_used = _provider_attempt_details(apollo, ap_role, search_depts, search_managers)
            if ok:
                paid_attempted = True
                attempted_depts.update(d_used)
                attempted_managers.update(m_used)
            if ap_li and not site_info.get("company_linkedin_url"):
                site_info["company_linkedin_url"] = ap_li
            candidates.extend(ap_cands)
        except Exception as exc:
            errors.append(f"apollo:{type(exc).__name__}")

    size_bucket, target_role, is_fuzzy = classify_size(employee_count)
    if hunter_snov_allowed and not _has_direct() and hunter and not hunter.disabled:
        try:
            candidates.extend(hunter.enrich(domain, target_role, departments=search_depts))
            ok, d_used, m_used = _provider_attempt_details(hunter, target_role, search_depts, ())
            if ok:
                paid_attempted = True
                attempted_depts.update(d_used)
                attempted_managers.update(m_used)
        except Exception as exc:
            errors.append(f"hunter:{type(exc).__name__}")

    if hunter_snov_allowed and not _has_direct() and snov and not snov.disabled:
        try:
            snov_emp, snov_cands = snov.enrich(
                domain, target_role, departments=search_depts, reporting_titles=reporting_titles,
            )
            if snov_emp and headcount_source in (None, "site_text"):
                employee_count = int(snov_emp)
                headcount_source = "snov"
                size_bucket, target_role, is_fuzzy = classify_size(employee_count)
            ok, d_used, m_used = _provider_attempt_details(snov, target_role, search_depts, ())
            if ok:
                paid_attempted = True
                attempted_depts.update(d_used)
                attempted_managers.update(m_used)
            candidates.extend(snov_cands)
        except Exception as exc:
            errors.append(f"snov:{type(exc).__name__}")

    # On refresh, reuse defensible evidence for existing departments alongside
    # newer discoveries. A negative verification overrides every cached copy.
    for old_person in company_candidates(old):
        if old_person.get("provider") != "jd_founder":
            candidates.append(old_person)
    candidates = _apply_email_checks(candidates, checks)
    site_info["people"] = _apply_email_checks(site_people, checks)

    picked = select_company_contact(
        size_bucket=size_bucket,
        target_role=target_role,
        is_fuzzy=is_fuzzy,
        candidates=candidates,
        site_info=site_info,
        mx_valid=mx_valid,
        mail_provider=mail_provider,
        domain=domain,
    )

    if checks:
        picked["notes"] = f"{picked.get('notes') or ''} hunter_checks:{len(checks)}".strip()
    now_iso = now.isoformat()
    paid_depts = sorted(prior_paid_depts | attempted_depts)
    paid_mgrs = sorted(prior_paid_managers | attempted_managers)
    return {
        "domain": domain,
        "company_name": info["company_name"],
        "company_website": info["company_website"],
        "source_table": info["source_table"],
        "jobs_30d": info["jobs_30d"],
        "employee_count": employee_count,
        "headcount_source": headcount_source,
        "size_bucket": size_bucket,
        "target_role": target_role,
        "mx_valid": mx_valid,
        "last_error": "; ".join(errors) or None,
        "discovery": {
            "version": 3,
            "checks": checks,
            "departments": sorted(info["departments"]),
            "manager_names": list(manager_names),
            "paid_attempted_at": now_iso if paid_attempted else prior_paid_at,
            "paid_departments": paid_depts,
            "paid_manager_names": paid_mgrs,
        },
        "enriched_at": now_iso,
        "updated_at": now_iso,
        **picked,
    }


def group_jobs_by_domain(jobs, today=None):
    cutoff_30d = ((today or date.today()) - timedelta(days=30)).isoformat()
    groups = {}
    skipped_no_domain = 0
    for j in jobs:
        dom = company_domain(j.get("company_website"))
        if not dom:
            skipped_no_domain += 1
            continue
        raw_site = str(j.get("company_website") or "").strip()
        parsed = urlparse(raw_site)
        scheme = parsed.scheme.lower() if parsed.scheme.lower() in {"http", "https"} else "https"
        raw_host = (parsed.hostname or "").strip().lower().rstrip(".")
        if (
            raw_host
            and _is_same_or_subdomain(raw_host, dom)
            and is_safe_public_url(f"{scheme}://{raw_host}", resolve_dns=False)
        ):
            host_out = raw_host
        else:
            host_out = dom
        clean_site = f"{scheme}://{host_out}"
        g = groups.setdefault(
            dom,
            {
                "company_name": (j.get("company_name") or dom).strip(),
                "company_website": clean_site,
                "source_table": j.get("source_table"),
                "jobs_30d": 0,
                "departments": set(),
                "company_description": set(), "job_description": set(), "openings": [],
            },
        )
        pub = str(j.get("published_at") or "")[:10]
        if not pub or pub >= cutoff_30d:
            g["jobs_30d"] += 1
        if j.get("department"):
            g["departments"].add(str(j["department"]).strip())
    return groups, skipped_no_domain


def _normalize_raw_descs(raw_descs):
    if not raw_descs:
        return {}
    if isinstance(raw_descs, dict):
        return raw_descs
    out = {}
    for row in raw_descs:
        table = row.get("source_table")
        jid = row.get("job_id") if row.get("job_id") is not None else row.get("id")
        if table and jid is not None:
            out[(table, jid)] = row.get("original_description") or ""
    return out


def _normalize_existing(existing):
    if not existing:
        return {}
    if isinstance(existing, dict):
        return existing
    return {r["domain"]: r for r in existing if r.get("domain")}


def _job_headcount(raw):
    # Department size, reports and project team sizes aren't company headcounts.
    company_claim = re.search(
        r"\b(?:we (?:are|employ|have)|our (?:company|organi[sz]ation) (?:has|employs)|"
        r"company size:|number of employees:)\s+"
        r"(?:a\s+)?(?:(?:company|global team|team|workforce) of\s+)?"
        r"(?:over |more than )?[\d,]+(?:\s*[-–]\s*[\d,]+)?\+?\s+(?:employees|people worldwide|team members)\b",
        raw or "", re.I,
    )
    return extract_headcount_from_text(company_claim[0]) if company_claim else None


def _prepare_domain(info, existing):
    """Plan provider work only for the positions that still need a contact."""
    info["existing"] = existing or {}
    covered, names, titles, managers = set(), Counter(), Counter(), []
    pending = Counter()
    all_covered = True
    for job, jd in info["openings"]:
        direct = [c for c in jd.get("candidates", []) if role_category(c["title"]) == "hiring_manager"]
        managers.extend(direct)
        if direct:
            continue
        all_covered = False
        if job.get("department"):
            pending[job["department"]] += 1
        names.update(jd.get("manager_names", []))
        titles.update(jd.get("reporting_titles", []))
    for c in company_candidates(info["existing"]):
        if work_email(c.get("email"), info["existing"].get("domain")) and c.get("email_status") in {"verified", "mx_valid"}:
            covered.update(d for d in pending if department_match(c.get("title"), [d]))
    info.update(
        job_managers=managers, all_jobs_have_manager=all_covered,
        search_departments=[d for d, _ in pending.most_common() if d not in covered],
        manager_names=list(names), reporting_titles=[t for t, _ in titles.most_common()],
    )


def _cached_coverage(info):
    """A complete result for one opening cannot keep another one off the queue."""
    existing = info["existing"]
    if not existing:
        return False
    return all(
        select_job_contact(job, jd, existing)["primary_email"]
        for job, jd in info["openings"]
    )


def _finalize_job_row(job, jd, company):
    decision = select_job_contact(job, jd, company)
    stamp = company.get("updated_at")
    decision["company_updated_at"] = isoparse(stamp).isoformat() if stamp else None
    decision["listing_id"] = job.get("id")
    jd["outreach"] = decision
    return {k: v for k, v in jd.items() if k not in {"candidates", "restricted", "manager_names", "reporting_titles"}}


def _run_enrichment_core(
    jobs,
    raw_descs,
    existing,
    *,
    refresh_days=DEFAULT_REFRESH_DAYS,
    limit=0,
    dry_run=True,
    skip_site_crawl=False,
    skip_wikidata=False,
    only_missing_headcount=False,
    only_missing_contacts=False,
    csv_out="",
    job_csv_out="",
    email_csv_out="",
    summary_out="",
    max_workers=DEFAULT_MAX_WORKERS,
    runtime_budget_sec=DEFAULT_RUN_BUDGET_SEC,
    db=None,
    tracker=None,
    apollo=None,
    hunter=None,
    snov=None,
    today=None,
    now=None,
):
    now = now or datetime.now(timezone.utc)
    today = today or now.date()
    run_deadline = (
        time.monotonic() + float(runtime_budget_sec)
        if runtime_budget_sec and runtime_budget_sec > 0
        else None
    )
    jobs = _dedupe_job_rows(jobs)
    groups, skipped_no_domain = group_jobs_by_domain(jobs, today=today)
    descs_map = _normalize_raw_descs(raw_descs)
    existing_map = _normalize_existing(existing)

    # Step 1: JD-first free extraction for all live jobs.
    jd_rows = []
    for j in jobs:
        raw = descs_map.get((j.get("source_table"), j.get("job_id")), "")
        dom = company_domain(j.get("company_website")) or None
        extracted = extract_jd_contacts(raw, comp_domain=dom or "")
        comp_desc = str(j.get("company_description") or "")
        if "<" in comp_desc and ">" in comp_desc:
            comp_desc = _html_to_text_and_links(comp_desc)[0]
        comp_restricted = bool(_RESTRICTED_RE.search(comp_desc))
        row_data = extracted or {
            "contact_name": None, "contact_email": None, "contact_linkedin_url": None,
            "hiring_clue": None, "emails": [], "linkedin_urls": [],
        }
        jd_rows.append({
            "source_table": j["source_table"],
            "job_id": j["job_id"],
            "domain": dom,
            "updated_at": now.isoformat(),
            **row_data,
            "restricted": bool(row_data.get("restricted") or comp_restricted),
        })

        if dom:
            groups[dom]["openings"].append((j, jd_rows[-1]))
            if count := extract_headcount_from_text(j.get("company_description")):
                groups[dom]["company_description"].add(count)
            if count := _job_headcount(raw):
                groups[dom]["job_description"].add(count)

    jd_by_domain = founders_by_domain(jd_rows)
    for dom, info in groups.items():
        _prepare_domain(info, existing_map.get(dom))

    apollo_enabled = bool(apollo and not getattr(apollo, "disabled", False))
    paid_enabled = any(p and not getattr(p, "disabled", False) for p in (apollo, hunter, snov))
    # Step 2: Parallel free checks (MX + site crawl + Wikidata) for new/stale/missing domains.
    todo = [
        (dom, info)
        for dom, info in sorted(groups.items(), key=_domain_priority_key)
        if _should_process_domain(
            existing_map.get(dom),
            refresh_days,
            now,
            only_missing_headcount=only_missing_headcount,
            only_missing_contacts=only_missing_contacts,
            info=info,
            paid_enabled=paid_enabled,
            apollo_enabled=apollo_enabled,
        )
    ]
    skipped_fresh = len(groups) - len(todo)
    if limit and limit > 0:
        todo = todo[:limit]

    workers = max(1, min(int(max_workers or DEFAULT_MAX_WORKERS), 12))
    free_results = {}
    budget_stopped = False
    deferred_domains = 0
    if todo:
        if workers == 1 or len(todo) == 1:
            for idx, (dom, info) in enumerate(todo):
                if run_deadline is not None and time.monotonic() >= run_deadline:
                    budget_stopped = True
                    deferred_domains = len(todo) - idx
                    print(f"::warning::Soft runtime budget reached; deferring {deferred_domains} remaining domains")
                    break
                free_results[dom] = _fetch_free_signals(
                    dom, info, skip_site_crawl=skip_site_crawl, skip_wikidata=skip_wikidata
                )
        else:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(todo)))
            future_map = {
                pool.submit(
                    _fetch_free_signals, dom, info, skip_site_crawl, skip_wikidata
                ): dom
                for dom, info in todo
            }
            try:
                timeout = max(0.1, run_deadline - time.monotonic()) if run_deadline is not None else None
                for fut in concurrent.futures.as_completed(future_map, timeout=timeout):
                    dom = future_map[fut]
                    try:
                        free_results[dom] = fut.result()
                    except Exception as exc:
                        free_results[dom] = (
                            None,
                            None,
                            {"emails": [], "company_linkedin_url": None, "people": [], "departments": []},
                            {},
                            [f"free:{type(exc).__name__}"],
                        )
            except concurrent.futures.TimeoutError:
                budget_stopped = True
                for fut in future_map:
                    fut.cancel()
                deferred_domains = len(todo) - len(free_results)
                print(f"::warning::Soft runtime budget reached during free checks; deferring {deferred_domains} domains")
            finally:
                pool.shutdown(wait=not budget_stopped, cancel_futures=budget_stopped)

    # Step 3: Sequential paid waterfall (strictly main-thread for CreditTracker safety)
    # with incremental per-company job_contacts flushes so a hard timeout never loses work.
    companies = dict(existing_map)
    results = []
    mail_providers = Counter()
    failed_domains = set()
    saved_job_keys = set()
    job_changes = job_errors = 0
    wikidata_hits = 0
    spa_detected = 0
    ready_todo = [(dom, info) for dom, info in todo if dom in free_results]
    for idx, (dom, info) in enumerate(ready_todo):
        if run_deadline is not None and time.monotonic() >= run_deadline:
            budget_stopped = True
            deferred_domains = len(todo) - len(results) - len(failed_domains)
            print(f"::warning::Soft runtime budget reached; deferring {deferred_domains} remaining domains")
            break
        mx_valid, mail_provider, site_info, wikidata_info, free_errors = free_results[dom]
        if mail_provider:
            mail_providers[mail_provider] += 1
        if wikidata_info.get("qid"):
            wikidata_hits += 1
        if site_info.get("spa_likely"):
            spa_detected += 1
        row = enrich_company(
            dom,
            info,
            apollo=apollo,
            hunter=hunter,
            snov=snov,
            skip_site_crawl=skip_site_crawl,
            skip_wikidata=skip_wikidata,
            precomputed_mx=(mx_valid, mail_provider),
            precomputed_site=site_info,
            precomputed_wikidata=wikidata_info,
            jd_candidates=jd_by_domain.get(dom, []),
            precomputed_errors=free_errors,
            refresh_days=refresh_days,
            now=now,
        )
        if not dry_run and db is not None:
            try:
                saved_row = _save_company(db, row, existing_map.get(dom))
            except Exception as exc:
                failed_domains.add(dom)
                print(f"::error::Failed to save company contact ({type(exc).__name__})")
                continue
            companies[dom] = saved_row
            results.append(saved_row)
            payloads = [_finalize_job_row(job, jd, saved_row) for job, jd in info["openings"]]
            if payloads:
                c, e = _save_jobs(db, payloads)
                job_changes += c
                job_errors += e
                saved_job_keys.update((p["source_table"], p["job_id"]) for p in payloads)
        else:
            companies[dom] = row
            results.append(row)

    # A cache hit skips external discovery, never the per-opening decision.
    remaining_payloads = []
    for job, jd in zip(jobs, jd_rows):
        company = companies.get(jd["domain"], {})
        payload = _finalize_job_row(job, jd, company)
        jd.pop("candidates", None)
        jd.pop("restricted", None)
        jd.pop("manager_names", None)
        jd.pop("reporting_titles", None)
        key = (jd["source_table"], jd["job_id"])
        if key not in saved_job_keys and jd["domain"] not in failed_domains:
            remaining_payloads.append(payload)

    if not dry_run and db is not None:
        if remaining_payloads:
            c, e = _save_jobs(db, remaining_payloads)
            job_changes += c
            job_errors += e
        if tracker:
            tracker.flush_status()

    active = [
        {**companies[dom], "jobs_30d": info["jobs_30d"]}
        for dom, info in groups.items() if dom in companies
    ]
    job_rows = [job_export(job, jd, companies.get(jd["domain"], {})) for job, jd in zip(jobs, jd_rows)]
    annotate_queue(job_rows)
    recipients = list(recipient_rows(job_rows))
    matched_jobs = sum(bool(r["primary_email"]) for r in job_rows)
    if csv_out:
        write_csv(active, csv_out)
    if job_csv_out:
        write_csv(job_rows, job_csv_out, JOB_FIELDS)
    if email_csv_out:
        write_csv(recipients, email_csv_out, EMAIL_FIELDS)

    direct_types = {"founder_or_exec", "hiring_manager_jd", "recruiting_hr", "direct_named"}
    summary = {
        "generated_at": now.isoformat(),
        "dry_run": bool(dry_run),
        "live_jobs": len(jobs),
        "unique_domains": len(groups),
        "skipped_no_domain": skipped_no_domain,
        "skipped_fresh_or_override": skipped_fresh,
        "jd_contacts_found": sum(bool(r["emails"] or r["linkedin_urls"] or r["hiring_clue"]) for r in jd_rows),
        "jobs_with_target_email": matched_jobs,
        "distinct_target_emails": len(recipients),
        "matched_by_role": dict(Counter(r["target_role"] for r in job_rows if r["primary_email"])),
        "job_statuses": dict(Counter(r["match_status"] for r in job_rows)),
        "job_queues": dict(Counter(r["queue"] for r in job_rows)),
        "verified_unrestricted_emails": sum(r["queue"] == "verified" for r in recipients),
        "restricted_emails": sum(r["restricted"] for r in recipients),
        "restricted_jobs": sum(r["restricted"] for r in job_rows),
        "review_leads": sum(bool(r["review_email"]) for r in job_rows),
        "target_email_checks": dict(Counter(r["primary_email_verified"] for r in recipients)),
        "companies_exported": len(active),
        "jobs_needing_research": len(jobs) - matched_jobs,
        "jd_direct_emails": sum(1 for r in jd_rows if r.get("contact_email")),
        "companies_processed": len(results),
        "actionable_contacts": sum(
            1 for r in results if r.get("primary_email") or r.get("primary_linkedin_url")
        ),
        "direct_named_emails": sum(1 for r in results if r.get("primary_email_type") in direct_types),
        "headcount_sources": dict(Counter(r.get("headcount_source") or "none" for r in results)),
        "mail_providers": dict(mail_providers),
        "wikidata_hits": wikidata_hits,
        "spa_detected": spa_detected,
        "hunter_verifications": sum(len((r.get("discovery") or {}).get("checks", {})) for r in results),
        "confidence": dict(Counter(r["confidence"] for r in results)),
        "email_types": dict(Counter(r["primary_email_type"] for r in results)),
        "email_verified": dict(Counter(r["primary_email_verified"] for r in results)),
        "providers": dict(Counter(r["source_provider"] or "none" for r in results)),
        "size_buckets": dict(Counter(r["size_bucket"] for r in results)),
        "mx_valid": dict(Counter(str(r["mx_valid"]) for r in results)),
        "upsert_errors": len(failed_domains) + job_errors,
        "company_write_failures": len(failed_domains),
        "job_batch_failures": job_errors,
        "job_rows_changed": job_changes,
        "budget_stopped": budget_stopped,
        "deferred_domains": deferred_domains,
        "missing_descriptions": sum(not descs_map.get((j["source_table"], j["job_id"])) for j in jobs),
        "providers_enabled": {
            "apollo": bool(apollo and not apollo.disabled),
            "hunter": bool(hunter and not hunter.disabled),
            "snov": bool(snov and not snov.disabled),
        },
        "credits_spent_this_run": dict(tracker.run_spend) if tracker else {},
        "provider_status": dict(tracker.last_status) if tracker else {},
    }
    if summary_out:
        write_summary(summary, summary_out)
    return results, jd_rows, summary


def enrich_from_snapshot(
    jobs,
    raw_descs=None,
    existing=None,
    *,
    days=0,
    refresh_days=DEFAULT_REFRESH_DAYS,
    limit=0,
    skip_site_crawl=False,
    skip_wikidata=False,
    only_missing_headcount=False,
    only_missing_contacts=False,
    dry_run=True,
    csv_out="",
    job_csv_out="",
    email_csv_out="",
    summary_out="",
    max_workers=DEFAULT_MAX_WORKERS,
    runtime_budget_sec=DEFAULT_RUN_BUDGET_SEC,
    use_providers=False,
    apollo=None,
    hunter=None,
    snov=None,
    tracker=None,
    today=None,
    now=None,
):
    """Run the production enrichment pipeline against an in-memory snapshot (no Supabase needed).

    Returns (results, jd_rows, summary).
    """
    now = now or datetime.now(timezone.utc)
    today = today or now.date()
    filtered_jobs = live_jobs(jobs or [], days, today)

    if tracker is None and (use_providers or apollo or hunter or snov):
        tracker = CreditTracker(db=None, dry_run=True)
    if use_providers and not dry_run:
        apollo = apollo or ApolloProvider(os.getenv("APOLLO_API_KEY"), tracker)
        hunter = hunter or HunterProvider(os.getenv("HUNTER_API_KEY"), tracker)
        snov = snov or SnovProvider(os.getenv("SNOV_CLIENT_ID"), os.getenv("SNOV_CLIENT_SECRET"), tracker)

    return _run_enrichment_core(
        filtered_jobs,
        raw_descs,
        existing,
        refresh_days=refresh_days,
        limit=limit,
        dry_run=dry_run,
        skip_site_crawl=skip_site_crawl,
        skip_wikidata=skip_wikidata,
        only_missing_headcount=only_missing_headcount,
        only_missing_contacts=only_missing_contacts,
        csv_out=csv_out,
        job_csv_out=job_csv_out,
        email_csv_out=email_csv_out,
        summary_out=summary_out,
        max_workers=max_workers,
        runtime_budget_sec=runtime_budget_sec,
        db=None,
        tracker=tracker,
        apollo=apollo,
        hunter=hunter,
        snov=snov,
        today=today,
        now=now,
    )


def run_pipeline(args, db=None):
    if getattr(args, "smoke_test", False):
        summary = run_smoke_test(summary_out=getattr(args, "summary_out", ""))
        if not summary["ok"]:
            sys.exit(1)
        return summary

    if db is None:
        from scraper_utils import create_supabase_from_env

        db = create_supabase_from_env()

    if not args.dry_run:
        # Fail before spending credits on a database still using the v2 schema.
        try:
            db.table("company_contacts").select("discovery").range(0, 0).execute()
            db.rpc("save_job_contacts", {"p_rows": []}).execute()
        except Exception:
            raise RuntimeError(
                "Outreach database preflight failed. Verify service-role access and sql/contact_enrichment.sql."
            ) from None

    now = datetime.now(timezone.utc)
    jobs = load_live_jobs(db, days=args.days, today=now.date())
    existing = load_existing_company_contacts(db)
    raw_descs = load_raw_descriptions(db, jobs)

    tracker = CreditTracker(db=db, dry_run=args.dry_run)
    tracker.load()
    apollo = hunter = snov = None
    if not args.dry_run and not getattr(args, "skip_paid", False):
        apollo = ApolloProvider(os.getenv("APOLLO_API_KEY"), tracker)
        hunter = HunterProvider(os.getenv("HUNTER_API_KEY"), tracker)
        snov = SnovProvider(os.getenv("SNOV_CLIENT_ID"), os.getenv("SNOV_CLIENT_SECRET"), tracker)

    _, _, summary = _run_enrichment_core(
        jobs,
        raw_descs,
        existing,
        refresh_days=args.refresh_days,
        limit=args.limit,
        dry_run=args.dry_run,
        skip_site_crawl=args.skip_site_crawl,
        skip_wikidata=getattr(args, "skip_wikidata", False),
        only_missing_headcount=getattr(args, "only_missing_headcount", False),
        only_missing_contacts=getattr(args, "only_missing_contacts", False),
        csv_out=args.csv_out,
        job_csv_out=args.job_csv_out,
        email_csv_out=args.email_csv_out,
        summary_out=getattr(args, "summary_out", ""),
        max_workers=getattr(args, "max_workers", DEFAULT_MAX_WORKERS),
        db=db,
        tracker=tracker,
        apollo=apollo,
        hunter=hunter,
        snov=snov,
        today=now.date(),
        now=now,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return summary


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Find founder or hiring manager contacts for live GFI jobs.")
    p.add_argument("--days", type=int, default=0, help="Lookback window in days (0 = all live jobs)")
    p.add_argument("--refresh-days", type=int, default=DEFAULT_REFRESH_DAYS)
    p.add_argument("--limit", type=int, default=0, help="Max domains to process (0 = no cap)")
    p.add_argument("--max-workers", type=int, default=DEFAULT_MAX_WORKERS, help="Parallel free-check workers (1-12)")
    p.add_argument("--dry-run", action="store_true", help="Do not write anything to Supabase")
    p.add_argument("--skip-site-crawl", action="store_true", help="Skip crawling company websites")
    p.add_argument("--skip-wikidata", action="store_true", help="Skip free Wikidata company enrichment")
    p.add_argument("--skip-paid", action="store_true", help="Skip Apollo, Hunter, and Snov calls (free signals only)")
    p.add_argument(
        "--only-missing-headcount",
        action="store_true",
        help="Process only non-override domains missing employee_count",
    )
    p.add_argument(
        "--only-missing-contacts",
        action="store_true",
        help="Process only non-override domains missing primary_email and primary_linkedin_url",
    )
    p.add_argument("--csv-out", default="", help="Company cache for live domains, including overrides")
    p.add_argument("--job-csv-out", default="", help="All live openings and evidence, one row per job")
    p.add_argument("--email-csv-out", default="", help="Matched work emails, one row per address")
    p.add_argument("--summary-out", default="", help="Write JSON run summary to path")
    p.add_argument("--smoke-test", action="store_true", help="Validate configured API keys without spending credits")
    return p.parse_args(argv)


if __name__ == "__main__":
    if run_pipeline(parse_args()).get("upsert_errors"):
        sys.exit(1)
