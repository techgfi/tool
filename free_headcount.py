"""Free public headcount discovery without invented midpoints or paid APIs."""

from __future__ import annotations

import base64
import html as html_lib
import ipaddress
import json
import os
import re
import socket
import sys
import time
import unicodedata
from datetime import date
from urllib.parse import quote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3 import PoolManager, connectionpool
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util import connection as urllib3_connection

from contact_matching import (
    _brand_label,
    _host_without_www,
    _is_same_or_subdomain,
)

MAX_EMPLOYEES = 5_000_000
OPEN_ROLE_FLOOR_THRESHOLD = 30
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 8
MAX_REDIRECTS = 4
MAX_JSON_BYTES = 1024 * 1024
MAX_TICKERS_BYTES = 2 * 1024 * 1024
MAX_HTML_BYTES = 512 * 1024
MAX_FILING_BYTES = 1536 * 1024
MAX_RAW_TEXT_LEN = 200

DEFAULT_USER_AGENT = "GFIContactEnrichment/1.0 (+https://growthforimpact.co)"
DEFAULT_SEC_USER_AGENT = (
    "GFIContactEnrichment/1.0 (+https://growthforimpact.co; research@growthforimpact.co)"
)

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SEC_ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik_num}/{accession}/{doc}"
SEC_ALLOWED_HOSTS = frozenset({"sec.gov", "www.sec.gov", "data.sec.gov"})

CH_API_BASE = "https://api.company-information.service.gov.uk"
CH_WEB_BASE = "https://find-and-update.company-information.service.gov.uk"
CH_ALLOWED_HOSTS = frozenset({
    "api.company-information.service.gov.uk",
    "document-api.company-information.service.gov.uk",
    "find-and-update.company-information.service.gov.uk",
})
_CH_DOC_REDIRECT_HOST_RE = re.compile(
    r"^document-api[^.]*\.s3(?:[.\-][a-z0-9]+)*\.amazonaws\.com$",
    re.I,
)
_CH_COMPANY_NUMBER_RE = re.compile(r"^[A-Z0-9]{6,10}$")

NORDIC_ALLOWED_HOSTS = frozenset({
    "allabolag.se",
    "www.allabolag.se",
    "proff.se",
    "www.proff.se",
    "proff.no",
    "www.proff.no",
    "bolagsfakta.se",
    "www.bolagsfakta.se",
})

WIKI_ALLOWED_LANGS = frozenset({"en", "sv", "no", "de", "fr"})
WIKI_ALLOWED_HOSTS = frozenset(f"{lang}.wikipedia.org" for lang in WIKI_ALLOWED_LANGS)

ALL_SOURCES = (
    "open_role_floor",
    "sec_edgar",
    "companies_house",
    "nordic_registry",
    "wikipedia",
)
VALID_STATUSES = frozenset({
    "ok",
    "not_found",
    "blocked",
    "rate_limited",
    "ambiguous",
    "error",
    "skipped",
})
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")

_COUNTRY_ALIASES = {
    "se": "SE", "swe": "SE", "sweden": "SE", "sverige": "SE",
    "no": "NO", "nor": "NO", "norway": "NO", "norge": "NO",
    "dk": "DK", "dnk": "DK", "denmark": "DK", "danmark": "DK",
    "fi": "FI", "fin": "FI", "finland": "FI", "suomi": "FI",
    "gb": "GB", "gbr": "GB", "uk": "GB", "united kingdom": "GB",
    "great britain": "GB", "england": "GB", "scotland": "GB",
    "wales": "GB", "northern ireland": "GB",
    "us": "US", "usa": "US", "u.s.": "US", "u.s.a.": "US",
    "united states": "US", "united states of america": "US",
    "de": "DE", "deu": "DE", "germany": "DE", "deutschland": "DE",
    "fr": "FR", "fra": "FR", "france": "FR",
}

_LEGAL_SUFFIX_TOKENS = frozenset({
    "the", "inc", "incorporated", "corp", "corporation", "co", "company",
    "llc", "llp", "lp", "ltd", "limited", "plc", "gmbh", "ag", "sa", "sas",
    "sarl", "bv", "nv", "ab", "aktiebolag", "publ", "public", "as", "asa",
    "oy", "oyj", "aps", "se", "kg", "kgaa", "srl", "spa", "pty", "pvt",
    "private", "holdings", "holding", "aktiengesellschaft", "and",
})

_NON_COMPANY_DESC_RE = re.compile(
    r"\b(?:disambiguation|wikimedia|video\s+game|album|film|movie|song|"
    r"television\s+series|novel|magazine|book|motorcycle|scooter|"
    r"municipality|river|mountain|lake|football\s+club|sports\s+club|"
    r"politician|actor|singer|writer|composer|species|genus)\b",
    re.I,
)
_STRONG_CHALLENGE_BODY_RE = re.compile(
    r"(?:just a moment\.\.\.|attention required!\s*\|\s*cloudflare|"
    r"cf_chl_opt|cf-browser-verification|captcha-delivery\.com|"
    r"incapsula incident id|verify you are human|px-captcha|"
    r"enable javascript and cookies to continue)",
    re.I,
)
_CHALLENGE_TITLE_RE = re.compile(
    r"<title[^>]*>[^<]*(?:just a moment|attention required|access denied|"
    r"robot check|captcha|security check|verify you are human)[^<]*</title>",
    re.I,
)
_GENDER_MARKER_RE = re.compile(
    r"\s*[\(\[]\s*(?:m/f/d|f/m/d|m/w/d|w/m/d|m/f/x|f/m/x|m/f|f/m|all genders|"
    r"gn|d/m/w|m/d/w|h/f|f/h)\s*[\)\]]\s*$",
    re.I,
)
_IGNORED_JOB_TITLES = frozenset({"n/a", "na", "none", "unknown", "tbd", "-"})

_NUMBER_TOKEN = r"([1-9]\d{0,2}(?:[,\s\u00a0]\d{3}){1,2}|[1-9]\d{0,6})"
_THOUSAND_TOKEN = r"(\d{1,4}(?:\.\d{1,2})?)\s*thousand"

_SEC_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_SEC_EMPLOYEE_SECTION_RE = re.compile(
    r"(?:human\s+capital(?:\s+resources|\s+management)?|"
    r"employees\s+and\s+human\s+capital|\bitem\s+1\b.{0,120}\bemployees\b|"
    r"\bemployees\b(?=\s+(?:as\s+of|we\s+had|we\s+employ|at\s+december|at\s+january|"
    r"at\s+march|at\s+june|at\s+september|our\s+workforce)))",
    re.I,
)
_SEC_REJECT_CONTEXT_RE = re.compile(
    r"\b(?:hired|recruited|added|terminated|laid\s+off|furloughed|eliminated|"
    r"reduced|attrition|turnover|represented\s+by\s+a?\s*union|collective\s+bargaining|"
    r"eligible|enrolled|participating|survey|respondents?|injur(?:y|ies)|"
    r"contractors?\s+only|temporary\s+employees|seasonal\s+employees|"
    r"board\s+of\s+directors|executive\s+officers?|directors?\s+and\s+officers?|"
    r"former\s+employees|new\s+employees|female|male|women|men|"
    r"minorities|veterans?|percent|%)\b",
    re.I,
)
_SEC_RANGE_PATTERNS = (
    re.compile(
        rf"\bbetween\s+{_NUMBER_TOKEN}\s+and\s+{_NUMBER_TOKEN}\s+"
        r"(?:full[- ]time(?:\s+equivalent)?\s+)?(?:employees|team\s+members|associates|staff|people)\b",
        re.I,
    ),
    re.compile(
        rf"(?<!\d){_NUMBER_TOKEN}\s*(?:[-–—]|to)\s*{_NUMBER_TOKEN}\s+"
        r"(?:full[- ]time(?:\s+equivalent)?\s+)?(?:employees|team\s+members|associates|staff|people)\b",
        re.I,
    ),
)
_SEC_FLOOR_PATTERNS = (
    re.compile(
        rf"\b(?:more\s+than|over|at\s+least|in\s+excess\s+of)\s+{_NUMBER_TOKEN}\s+"
        r"(?:full[- ]time(?:\s+equivalent)?\s+|global\s+|worldwide\s+|permanent\s+)?"
        r"(?:employees|team\s+members|associates|staff|professionals|people)\b",
        re.I,
    ),
    re.compile(
        rf"\b(?:more\s+than|over|at\s+least|in\s+excess\s+of)\s+{_THOUSAND_TOKEN}\s+"
        r"(?:full[- ]time(?:\s+equivalent)?\s+|global\s+|worldwide\s+|permanent\s+)?"
        r"(?:employees|team\s+members|associates|staff|professionals|people)\b",
        re.I,
    ),
    re.compile(
        rf"(?<!\d){_NUMBER_TOKEN}\s*(?:\+|\s+or\s+more)\s+"
        r"(?:full[- ]time(?:\s+equivalent)?\s+|global\s+|worldwide\s+|permanent\s+)?"
        r"(?:employees|team\s+members|associates|staff|professionals|people)\b",
        re.I,
    ),
)
_SEC_EXACT_PATTERNS = (
    re.compile(
        r"\b(?:employed|employ(?:s|ed)?|had|have|total(?:ed|s|ing)?(?:\s+of)?|"
        r"workforce\s+(?:of|totaled|consisted\s+of)|comprised\s+of|consisted\s+of|"
        r"approximately|approx\.?|about|roughly|nearly|almost)\s+"
        r"(?:approximately\s+|approx\.?\s+|about\s+|roughly\s+|nearly\s+)?"
        rf"{_NUMBER_TOKEN}\s+"
        r"(?:full[- ]time(?:\s+equivalent)?\s+|permanent\s+|regular\s+|active\s+|total\s+|global\s+|worldwide\s+)?"
        r"(?:employees|fte\s+employees|full[- ]time\s+equivalents|ftes|associates|team\s+members|staff|people)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:employed|employ(?:s|ed)?|had|have|total(?:ed|s|ing)?(?:\s+of)?|"
        r"approximately|approx\.?|about|roughly)\s+"
        r"(?:approximately\s+|approx\.?\s+|about\s+|roughly\s+)?"
        rf"{_THOUSAND_TOKEN}\s+"
        r"(?:full[- ]time(?:\s+equivalent)?\s+|global\s+|worldwide\s+)?"
        r"(?:employees|fte\s+employees|associates|team\s+members|staff|people)\b",
        re.I,
    ),
)

_NORDIC_INACTIVE_STATUS_RE = re.compile(
    r"\b(?:avregistrerad|konkurs|likvidation|upplöst|fusionerad|upphört|"
    r"opphørt|slettet|avvikling|tvangsavvikling|inactive|dissolved|liquidat)\b",
    re.I,
)
_CH_INACTIVE_STATUS_RE = re.compile(
    r"\b(?:dissolved|liquidation|receivership|administration|closed|"
    r"converted-closed|insolvency|removed)\b",
    re.I,
)
_CH_EMP_LABEL_RE = re.compile(
    r"(?:average\s+number\s+of\s+(?:persons\s+employed|employees)|"
    r"mean\s+number\s+of\s+employees|number\s+of\s+employees)",
    re.I,
)
_NORDIC_EMP_LABEL_RE = re.compile(
    r"^(?:antal\s+)?anst[aä]llda(?:\s*\(.*\))?$|"
    r"^(?:antall\s+)?ansatte(?:\s*\(.*\))?$|"
    r"^medeltal\s+anst[aä]llda$",
    re.I,
)
_NORDIC_GROUP_KEYS = (
    "corporateAccounts", "corporateStructure", "groupAccounts", "koncern",
    "koncernnyckeltal", "konsern", "group",
)
_NORDIC_SINGLE_KEYS = (
    "companyAccounts", "company", "moderbolag", "parent", "annualReports",
)
_NORDIC_EMP_KEYS = frozenset({
    "employees", "numberofemployees", "numemployees", "employeecount",
    "antal_anstallda", "antalanstallda", "anstallda", "anställda",
    "antallansatte", "ansatte", "averageemployees",
})
_NORDIC_WEBSITE_KEYS = frozenset({
    "website", "websiteurl", "homepage", "homepageurl", "officialwebsite",
    "hemsida", "webbplats", "hjemmeside", "internett",
})
_NON_OFFICIAL_HOSTS = frozenset({
    "allabolag.se", "proff.se", "proff.no", "bolagsfakta.se",
    "linkedin.com", "facebook.com", "twitter.com", "x.com",
    "instagram.com", "youtube.com", "wikipedia.org", "wikimedia.org",
    "web.archive.org",
})
_NORDIC_NAME_KEYS = frozenset({
    "name", "legalname", "companyname", "bolagsnamn", "firmanavn", "navn",
})
_NORDIC_STATUS_KEYS = frozenset({
    "status", "companystatus", "bolagsstatus", "statuscode",
})


def _truncate(text, limit=MAX_RAW_TEXT_LEN):
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def _normalize_count(raw):
    if isinstance(raw, bool):
        return None
    if isinstance(raw, float):
        if not raw.is_integer():
            return None
        raw = int(raw)
    if isinstance(raw, int):
        return raw if 1 <= raw <= MAX_EMPLOYEES else None
    text = str(raw or "").strip().replace("\u00a0", " ").replace("\u202f", " ")
    text = text.strip(".,;:+")
    if re.fullmatch(r"\d{1,3}(?:[,\s]\d{3}){1,2}", text):
        val = int(re.sub(r"[,\s]", "", text))
        return val if 1 <= val <= MAX_EMPLOYEES else None
    if re.fullmatch(r"\d{1,7}", text):
        val = int(text)
        return val if 1 <= val <= MAX_EMPLOYEES else None
    return None


def _normalize_band(lo, hi):
    lo_n = _normalize_count(lo)
    hi_n = _normalize_count(hi)
    if lo_n is None or hi_n is None or lo_n > hi_n:
        return None
    return lo_n, hi_n


def _make_claim(source, status, *, source_url=None, count=None, min_val=None, max_val=None, raw_text=""):
    st = status if status in VALID_STATUSES else "error"
    exact = _normalize_count(count) if st == "ok" and count is not None else None
    lo, hi = None, None
    if st == "ok" and exact is None and min_val is not None and max_val is not None:
        band = _normalize_band(min_val, max_val)
        if band is None:
            st = "error"
        else:
            lo, hi = band
    elif st == "ok" and exact is None:
        st = "not_found"
    return {
        "source": source,
        "source_url": source_url,
        "count": exact,
        "min": lo,
        "max": hi,
        "raw_text": _truncate(raw_text),
        "status": st,
    }


_UNAMBIGUOUS_US_STATE_CODES = frozenset({
    "ak", "az", "ct", "dc", "fl", "hi", "ia", "ks", "ky", "mi", "nd", "nh",
    "nj", "nm", "nv", "ny", "oh", "ok", "or", "ri", "tx", "ut", "vt", "wa",
    "wi", "wv", "wy",
})


def _normalize_country(raw):
    text = re.sub(r"\s*[\(\[].*?[\)\]]\s*$", "", str(raw or ""))
    text = re.sub(r"\s*[-–—]\s*(?:remote|hybrid|on[\s\-]?site|wfh)\b.*$", "", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip(" ,.;:-").lower()
    if not text:
        return None
    if text in _COUNTRY_ALIASES:
        return _COUNTRY_ALIASES[text]
    if len(text) == 2 and text.isalpha():
        if text in _UNAMBIGUOUS_US_STATE_CODES:
            return "US"
        return text.upper()
    try:
        import pycountry

        found = pycountry.countries.lookup(text)
        return found.alpha_2.upper()
    except Exception:
        return None


def _normalize_countries(countries):
    out = set()
    for c in countries or ():
        code = _normalize_country(c)
        if code:
            out.add(code)
    return out


def _ascii_fold(text):
    norm = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def _name_tokens(name, strip_legal=True):
    text = _ascii_fold(name).lower().replace("&", " and ")
    text = re.sub(r"\ba\s*/\s*s\b", " as ", text)
    text = re.sub(r"\bu\s*\.\s*s\s*\.\s*a\.?\b", " usa ", text)
    words = [w for w in re.split(r"[^a-z0-9]+", text) if w]
    if strip_legal:
        words = [w for w in words if w not in _LEGAL_SUFFIX_TOKENS]
    return words


def _extract_host(raw_url):
    val = str(raw_url or "").strip()
    if not val:
        return ""
    if not val.startswith(("http://", "https://")):
        val = "https://" + val
    try:
        host = (urlparse(val).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""
    return host if "." in host else ""


def _domain_matches_target(candidate_url, target_domain):
    cand_host = _extract_host(candidate_url)
    target = _host_without_www(target_domain)
    if not cand_host or not target:
        return False
    if _is_same_or_subdomain(cand_host, target):
        return True
    first, _, rest = target.partition(".")
    if first in {"careers", "jobs", "corporate"} and "." in rest:
        return _is_same_or_subdomain(cand_host, rest)
    return False


def _entity_matches(
    target_domain,
    target_name,
    candidate_name,
    *,
    candidate_urls=(),
    candidate_country=None,
    target_countries=(),
    allow_single_token=False,
    require_domain_if_urls=True,
    require_domain=False,
):
    """Strict anti-homonym check. Returns (matched: bool, reason: str)."""
    urls = [u for u in (candidate_urls or ()) if _extract_host(u)]
    if urls:
        for u in urls:
            if _domain_matches_target(u, target_domain):
                return True, "domain_match"
        if require_domain or require_domain_if_urls:
            return False, "website_mismatch"

    if require_domain:
        return False, "missing_domain_evidence"

    cand_tokens = _name_tokens(candidate_name, strip_legal=True)
    if not cand_tokens:
        return False, "empty_candidate_name"

    target_tokens = _name_tokens(target_name, strip_legal=True)
    if not target_tokens and target_domain:
        brand = _ascii_fold(_brand_label(target_domain)).lower()
        target_tokens = [w for w in re.split(r"[^a-z0-9]+", brand) if w]
    if not target_tokens:
        return False, "empty_target_name"

    cand_set = set(cand_tokens)
    target_set = set(target_tokens)
    if cand_set != target_set:
        return False, "homonym_token_mismatch"
    if cand_tokens != target_tokens:
        return False, "token_order_mismatch"

    t_countries = _normalize_countries(target_countries)
    c_country = _normalize_country(candidate_country) if candidate_country else None
    if t_countries and c_country and c_country not in t_countries:
        return False, "country_mismatch"

    if len(target_tokens) == 1 and not allow_single_token:
        return False, "ambiguous_single_token"
    if len(target_tokens) == 1 and len(target_tokens[0]) < 3:
        return False, "too_short_single_token"
    return True, "name_exact"


def _is_public_ip(ip_obj):
    if ip_obj.is_multicast or ip_obj.is_private or ip_obj.is_loopback:
        return False
    if ip_obj.is_reserved or ip_obj.is_link_local or ip_obj.is_unspecified:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            return _is_public_ip(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            return _is_public_ip(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            server_ip, client_ip = ip_obj.teredo
            if not _is_public_ip(server_ip) or not _is_public_ip(client_ip):
                return False
        if ip_obj in _NAT64_WELL_KNOWN or ip_obj in _NAT64_LOCAL_USE:
            embedded_v4 = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
            return _is_public_ip(embedded_v4)
    return ip_obj.is_global


def _resolve_public_ips(host):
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
                    self, f"Connection to {self.host} timed out. (connect timeout={self.timeout})"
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
            num_pools=connections, maxsize=maxsize, block=block, **pool_kwargs
        )
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PinnedHTTPConnectionPool,
            "https": _PinnedHTTPSConnectionPool,
        }


def _build_safe_session():
    session = requests.Session()
    session.trust_env = False
    for scheme in ("http://", "https://"):
        session.mount(scheme, _PinnedPublicIPAdapter())
    return session


def is_safe_public_url(url, resolve_dns=True, cache=None):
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
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".localdomain")):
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
        ok = bool(_resolve_public_ips(host))
    except OSError:
        ok = False
    if cache is not None:
        cache[host] = ok
    return ok


def _host_allowed(url, allowed_hosts=None, extra_host_re=None):
    if not allowed_hosts and extra_host_re is None:
        return True
    try:
        host = (urlparse(url).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if allowed_hosts and host in allowed_hosts:
        return True
    if extra_host_re and extra_host_re.match(host):
        return True
    return False


def _detect_block_or_challenge(status_code, headers, body):
    hdrs = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    if status_code == 429:
        return "rate_limited", "http_429"
    if status_code in (401, 403, 451):
        return "blocked", f"http_{status_code}"
    if hdrs.get("cf-mitigated") == "challenge" or "x-datadome" in hdrs:
        return "blocked", "challenge_header"
    sample = (body or "")[:150_000]
    if status_code == 503 and (
        "cloudflare" in hdrs.get("server", "")
        or "cf-ray" in hdrs
        or _STRONG_CHALLENGE_BODY_RE.search(sample)
        or _CHALLENGE_TITLE_RE.search(sample[:8192])
    ):
        return "blocked", "challenge_503"
    if sample and (
        _STRONG_CHALLENGE_BODY_RE.search(sample)
        or _CHALLENGE_TITLE_RE.search(sample[:8192])
    ):
        return "blocked", "challenge_body"
    return None, ""


def _read_bounded_body(resp, max_bytes, allow_truncate=False):
    headers = getattr(resp, "headers", None) or {}
    cl = headers.get("Content-Length")
    if cl is not None and not allow_truncate:
        try:
            if int(str(cl).strip()) > max_bytes:
                return None, "payload_too_large"
        except ValueError:
            pass
    if not isinstance(resp, requests.Response):
        raw_text = getattr(resp, "text", "")
        if raw_text is None:
            raw_text = ""
        if not isinstance(raw_text, str):
            raw_text = raw_text.decode("utf-8", errors="replace")
        raw_bytes = raw_text.encode("utf-8", errors="replace")
        if len(raw_bytes) > max_bytes:
            if not allow_truncate:
                return None, "payload_too_large"
            raw_bytes = raw_bytes[:max_bytes]
        return raw_bytes.decode("utf-8", errors="replace"), ""
    chunks = []
    size = 0
    for chunk in resp.iter_content(chunk_size=16384):
        if not chunk:
            continue
        remaining = max_bytes - size
        if len(chunk) > remaining:
            if not allow_truncate:
                return None, "payload_too_large"
            chunks.append(chunk[:remaining])
            size = max_bytes
            break
        chunks.append(chunk)
        size += len(chunk)
        if size >= max_bytes and allow_truncate:
            break
    encoding = getattr(resp, "encoding", None) or "utf-8"
    return b"".join(chunks).decode(encoding, errors="replace"), ""


def _normalize_fetch_result(result, fallback_url):
    if result is None:
        return None
    if isinstance(result, dict):
        status = result.get("status_code", result.get("status", 200))
        body = result.get("body", result.get("text", ""))
        headers = result.get("headers") or {}
        final_url = result.get("final_url", result.get("url", fallback_url))
        return int(status), str(body or ""), dict(headers), str(final_url or fallback_url)
    if isinstance(result, tuple):
        if len(result) == 4:
            status, body, headers, final_url = result
            return int(status), str(body or ""), dict(headers or {}), str(final_url or fallback_url)
        if len(result) == 2:
            final_url, body = result
            if final_url is None and body is None:
                return None
            return 200, str(body or ""), {}, str(final_url or fallback_url)
    if hasattr(result, "status_code"):
        text = getattr(result, "text", "")
        headers = dict(getattr(result, "headers", None) or {})
        final_url = str(getattr(result, "url", None) or fallback_url)
        return int(result.status_code), str(text or ""), headers, final_url
    return None


_SENSITIVE_REDIRECT_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "x-subscription-token",
    "x-api-key",
})


def _url_origin(url):
    parsed = urlparse(str(url or ""))
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    return scheme, host, port


def _strip_sensitive_headers_on_redirect(req_headers, old_url, new_url):
    if _url_origin(old_url) == _url_origin(new_url):
        return req_headers
    return {k: v for k, v in req_headers.items() if str(k).lower() not in _SENSITIVE_REDIRECT_HEADERS}


def _http_fetch(
    url,
    *,
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    headers=None,
    max_bytes=MAX_HTML_BYTES,
    expect_json=False,
    allow_truncate=False,
    allowed_hosts=None,
    extra_host_re=None,
    deadline=None,
    safe_cache=None,
):
    """Fetch URL safely. Returns (status, body, final_url, detail)."""
    current = str(url or "").strip()
    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)
    safe_check = is_safe_url or (lambda u: is_safe_public_url(u, resolve_dns=True, cache=safe_cache))

    for hop in range(MAX_REDIRECTS + 1):
        if deadline is not None and time.monotonic() >= deadline:
            return "skipped", "", current, "deadline_exceeded"
        if not _host_allowed(current, allowed_hosts=allowed_hosts, extra_host_re=extra_host_re):
            return "blocked", "", current, "disallowed_host"
        if not safe_check(current):
            return "blocked", "", current, "unsafe_url"

        timeout = (CONNECT_TIMEOUT, READ_TIMEOUT)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                return "skipped", "", current, "deadline_exceeded"
            timeout = (min(CONNECT_TIMEOUT, remaining), min(READ_TIMEOUT, remaining))

        if fetch_fn is not None:
            try:
                raw_res = fetch_fn(
                    current,
                    headers=dict(req_headers),
                    timeout=timeout,
                    max_bytes=max_bytes,
                )
            except Exception as exc:
                return "error", "", current, f"fetch_error:{type(exc).__name__}"
            norm = _normalize_fetch_result(raw_res, current)
            if norm is None:
                return "error", "", current, "empty_fetch_response"
            status_code, body, resp_headers, final_url = norm
            if status_code in REDIRECT_STATUS_CODES:
                loc = (resp_headers.get("Location") or resp_headers.get("location") or "").strip()
                if not loc or hop >= MAX_REDIRECTS:
                    return "error", "", current, "redirect_limit"
                next_url = urljoin(current, loc)
                req_headers = _strip_sensitive_headers_on_redirect(req_headers, current, next_url)
                current = next_url
                continue
            if final_url and final_url != current:
                if not _host_allowed(final_url, allowed_hosts=allowed_hosts, extra_host_re=extra_host_re):
                    return "blocked", "", final_url, "disallowed_redirect_host"
                if not safe_check(final_url):
                    return "blocked", "", final_url, "unsafe_redirect_url"
            if len(body.encode("utf-8", errors="replace")) > max_bytes:
                if not allow_truncate:
                    return "error", "", final_url, "payload_too_large"
                body = body.encode("utf-8", errors="replace")[:max_bytes].decode("utf-8", errors="replace")
            block_status, block_detail = _detect_block_or_challenge(status_code, resp_headers, body)
            if block_status:
                return block_status, "", final_url, block_detail
            if status_code in (404, 410):
                return "not_found", "", final_url, f"http_{status_code}"
            if status_code != 200:
                return "error", "", final_url, f"http_{status_code}"
            return "ok", body, final_url, ""

        resp = None
        try:
            resp = session.get(
                current,
                headers=dict(req_headers),
                timeout=timeout,
                stream=True,
                allow_redirects=False,
            )
            resp_headers = dict(getattr(resp, "headers", None) or {})
            status_code = int(resp.status_code)
            if status_code in REDIRECT_STATUS_CODES:
                loc = (resp_headers.get("Location") or resp_headers.get("location") or "").strip()
                if not loc or hop >= MAX_REDIRECTS:
                    return "error", "", current, "redirect_limit"
                next_url = urljoin(current, loc)
                req_headers = _strip_sensitive_headers_on_redirect(req_headers, current, next_url)
                current = next_url
                continue
            block_status, block_detail = _detect_block_or_challenge(status_code, resp_headers, "")
            if block_status:
                return block_status, "", current, block_detail
            if status_code in (404, 410):
                return "not_found", "", current, f"http_{status_code}"
            if status_code != 200:
                return "error", "", current, f"http_{status_code}"
            ctype = str(resp_headers.get("Content-Type") or resp_headers.get("content-type") or "").lower()
            if expect_json:
                if ctype and "json" not in ctype and "text/plain" not in ctype:
                    return "error", "", current, "unexpected_content_type"
            elif ctype and not any(tok in ctype for tok in ("html", "xml", "text/plain", "text/")):
                return "error", "", current, "unexpected_content_type"
            body, read_err = _read_bounded_body(resp, max_bytes, allow_truncate=allow_truncate)
            if read_err:
                return "error", "", current, read_err
            block_status, block_detail = _detect_block_or_challenge(status_code, resp_headers, body)
            if block_status:
                return block_status, "", current, block_detail
            return "ok", body, current, ""
        except Exception as exc:
            return "error", "", current, f"request_error:{type(exc).__name__}"
        finally:
            if resp is not None and hasattr(resp, "close"):
                try:
                    resp.close()
                except Exception:
                    pass
    return "error", "", current, "redirect_limit"


def _parse_json_safe(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _normalize_job_title(title):
    cleaned = re.sub(r"\s+", " ", str(title or "")).strip()
    cleaned = _GENDER_MARKER_RE.sub("", cleaned).strip()
    cleaned = cleaned.strip(" -–—,:;|/.").lower()
    if not cleaned or len(cleaned) < 2 or cleaned in _IGNORED_JOB_TITLES:
        return ""
    return cleaned


def compute_open_role_floor(
    open_job_titles=(),
    *,
    open_job_count=None,
    threshold=OPEN_ROLE_FLOOR_THRESHOLD,
):
    """Return a conservative floor claim when verified non-duplicate open roles >= threshold."""
    unique_titles = {norm for t in (open_job_titles or ()) if (norm := _normalize_job_title(t))}
    verified_count = 0
    if isinstance(open_job_count, int) and not isinstance(open_job_count, bool) and open_job_count > 0:
        verified_count = min(open_job_count, MAX_EMPLOYEES)
    role_count = max(len(unique_titles), verified_count)
    if role_count >= threshold:
        return _make_claim(
            "open_role_floor",
            "ok",
            source_url=None,
            min_val=role_count,
            max_val=MAX_EMPLOYEES,
            raw_text=f"{role_count} distinct open roles/postings",
        )
    return _make_claim(
        "open_role_floor",
        "skipped",
        raw_text=f"{role_count} distinct open roles (<{threshold})",
    )


def _match_sec_tickers(tickers_data, domain, company_name):
    if isinstance(tickers_data, dict):
        entries = list(tickers_data.values())
    elif isinstance(tickers_data, list):
        entries = tickers_data
    else:
        return None, "error", "invalid_tickers_schema"

    exact_matches = []
    seen_ciks = set()
    target_tokens = _name_tokens(company_name, strip_legal=True)
    if not target_tokens and domain:
        target_tokens = [w for w in re.split(r"[^a-z0-9]+", _ascii_fold(_brand_label(domain)).lower()) if w]
    if not target_tokens:
        return None, "skipped", "missing_company_name"

    for row in entries:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        raw_cik = row.get("cik_str")
        if not title or raw_cik is None:
            continue
        try:
            cik_num = int(str(raw_cik).strip())
        except ValueError:
            continue
        if cik_num <= 0 or cik_num in seen_ciks:
            continue
        cand_tokens = _name_tokens(title, strip_legal=True)
        if cand_tokens == target_tokens:
            seen_ciks.add(cik_num)
            exact_matches.append((cik_num, title, str(row.get("ticker") or "").strip()))
    if not exact_matches and target_tokens:
        # Relaxed fallback for DBAs/short names when only one SEC title starts with target tokens.
        prefix_matches = []
        prefix_seen = set()
        for row in entries:
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or "").strip()
            raw_cik = row.get("cik_str")
            if not title or raw_cik is None:
                continue
            try:
                cik_num = int(str(raw_cik).strip())
            except ValueError:
                continue
            if cik_num <= 0 or cik_num in prefix_seen:
                continue
            cand_tokens = _name_tokens(title, strip_legal=True)
            if len(target_tokens) >= 2 and cand_tokens[:len(target_tokens)] == target_tokens:
                prefix_seen.add(cik_num)
                prefix_matches.append((cik_num, title, str(row.get("ticker") or "").strip()))
        if len(prefix_matches) == 1:
            exact_matches = prefix_matches

    if not exact_matches:
        return None, "not_found", "no_sec_ticker_match"
    if len(exact_matches) > 1:
        return None, "ambiguous", f"multiple_sec_matches:{len(exact_matches)}"
    return exact_matches[0], "ok", ""


def _sec_country_from_submission(sub):
    addrs = sub.get("addresses") if isinstance(sub.get("addresses"), dict) else {}
    biz = addrs.get("business") if isinstance(addrs.get("business"), dict) else {}
    state_or_country = str(biz.get("stateOrCountry") or "").strip().upper()
    if not state_or_country:
        return None
    if len(state_or_country) == 2 and state_or_country in {
        "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI",
        "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN",
        "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH",
        "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA",
        "WV", "WI", "WY", "PR",
    }:
        return "US"
    # SEC uses X0/X1/etc. for foreign jurisdictions or 2-letter codes like E9/V7.
    desc = str(biz.get("stateOrCountryDescription") or "").strip()
    if desc:
        return _normalize_country(desc)
    return None


def _pick_sec_annual_filing(sub, current_year, max_age_years=2):
    recent = ((sub.get("filings") or {}).get("recent")) or {}
    forms = recent.get("form") or []
    accessions = recent.get("accessionNumber") or []
    dates = recent.get("filingDate") or []
    docs = recent.get("primaryDocument") or []
    allowed_forms = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F"}
    best = None
    for idx, form in enumerate(forms):
        f_up = str(form or "").strip().upper()
        if f_up not in allowed_forms:
            continue
        if idx >= len(accessions) or idx >= len(dates) or idx >= len(docs):
            continue
        filing_date = str(dates[idx] or "").strip()
        m_yr = _SEC_YEAR_RE.match(filing_date)
        if not m_yr:
            continue
        yr = int(m_yr.group(1))
        if yr < current_year - max_age_years or yr > current_year:
            continue
        acc = re.sub(r"[^0-9]", "", str(accessions[idx] or ""))
        doc = str(docs[idx] or "").strip().lstrip("/")
        if not acc or len(acc) != 18 or not doc or ".." in doc or "\\" in doc:
            continue
        if not re.fullmatch(r"[A-Za-z0-9._\-/]+", doc):
            continue
        key = (filing_date, 1 if not f_up.endswith("/A") else 0)
        if best is None or key > best[0]:
            best = (key, f_up, filing_date, acc, doc)
    return best[1:] if best else None


def _parse_sec_number(raw, is_thousand=False):
    if is_thousand:
        try:
            val = float(str(raw).strip()) * 1000.0
        except ValueError:
            return None
        return _normalize_count(val) if val.is_integer() else None
    return _normalize_count(raw)


def _strip_html_text(raw_html):
    soup = BeautifulSoup(raw_html or "", "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True))


def _is_official_company_url(raw_url):
    host = _host_without_www(_extract_host(raw_url))
    if not host:
        return False
    return not any(host == blocked or host.endswith("." + blocked) for blocked in _NON_OFFICIAL_HOSTS)


def _sec_clause_context(chunk, start, end):
    # Stop trailing rejection at clause boundaries (", including ...", ";", ".")
    # so "had 5,400 employees worldwide, including 300 represented by a union" stays valid.
    left_slice = chunk[max(0, start - 90):start]
    right_slice = chunk[end:min(len(chunk), end + 90)]
    left_cut = max((left_slice.rfind(sep) for sep in (". ", "; ", "\n")), default=-1)
    if left_cut >= 0:
        left_slice = left_slice[left_cut + 2:]
    right_split = re.split(r"(?:,\s*(?:including|of\s+which|of\s+whom|where|while)\b|[.;])", right_slice, maxsplit=1, flags=re.I)
    right_slice = right_split[0] if right_split else right_slice
    return left_slice + chunk[start:end] + right_slice


def extract_sec_employee_claim(text, *, current_year=None, source_url=None):
    """Extract total employee count or band from SEC 10-K/20-F Human Capital text."""
    yr_now = current_year or date.today().year
    plain = _strip_html_text(text) if "<" in (text or "") else re.sub(r"\s+", " ", text or "")
    if not plain:
        return None

    windows = []
    for m in _SEC_EMPLOYEE_SECTION_RE.finditer(plain):
        start = max(0, m.start() - 100)
        end = min(len(plain), m.end() + 4000)
        windows.append(plain[start:end])
    search_chunks = windows[:6] if windows else [plain[:120_000]]

    findings = []
    for chunk in search_chunks:
        for pat in _SEC_RANGE_PATTERNS:
            for m in pat.finditer(chunk):
                ctx = _sec_clause_context(chunk, m.start(), m.end())
                if _SEC_REJECT_CONTEXT_RE.search(ctx):
                    continue
                band = _normalize_band(_parse_sec_number(m.group(1)), _parse_sec_number(m.group(2)))
                if band:
                    years = [int(y) for y in _SEC_YEAR_RE.findall(ctx) if 2000 <= int(y) <= yr_now]
                    yr = max(years) if years else 0
                    findings.append((yr, 2, "band", None, band[0], band[1], ctx))
        for pat in _SEC_FLOOR_PATTERNS:
            is_k = "thousand" in pat.pattern
            for m in pat.finditer(chunk):
                before_floor = chunk[max(0, m.start() - 15):m.start()]
                if re.search(r"\b(?:no|not|never)\s*$", before_floor, re.I):
                    continue
                ctx = _sec_clause_context(chunk, m.start(), m.end())
                if _SEC_REJECT_CONTEXT_RE.search(ctx):
                    continue
                lo = _parse_sec_number(m.group(1), is_thousand=is_k)
                if lo:
                    years = [int(y) for y in _SEC_YEAR_RE.findall(ctx) if 2000 <= int(y) <= yr_now]
                    yr = max(years) if years else 0
                    findings.append((yr, 1, "band", None, lo, MAX_EMPLOYEES, ctx))
        for pat in _SEC_EXACT_PATTERNS:
            is_k = "thousand" in pat.pattern
            for m in pat.finditer(chunk):
                before = chunk[max(0, m.start() - 35):m.start()]
                before_num = chunk[max(0, m.start(1) - 35):m.start(1)]
                after_num = chunk[m.end(1):min(len(chunk), m.end(1) + 20)]
                ctx = _sec_clause_context(chunk, m.start(), m.end())
                upper_reject_re = r"\b(?:more\s+than|over|at\s+least|between|fewer\s+than|less\s+than|under|below|up\s+to|no\s+more\s+than|at\s+most)\s*$"
                if re.search(upper_reject_re, before, re.I) or re.search(upper_reject_re, before_num, re.I):
                    continue
                if re.search(r"^\s*(?:million|billion|[-–—]|to\s+\d|or\s+more|\+)", after_num, re.I):
                    continue
                if _SEC_REJECT_CONTEXT_RE.search(ctx):
                    continue
                val = _parse_sec_number(m.group(1), is_thousand=is_k)
                if val:
                    years = [int(y) for y in _SEC_YEAR_RE.findall(ctx) if 2000 <= int(y) <= yr_now]
                    yr = max(years) if years else 0
                    global_bonus = 1 if re.search(r"\b(?:worldwide|globally|total|full[- ]time\s+equivalent|as\s+of)\b", ctx, re.I) else 0
                    findings.append((yr, 3 + global_bonus, "exact", val, None, None, ctx))

    if not findings:
        return None
    # Filter stale year-tagged disclosures if a year is present.
    latest_yr = max(f[0] for f in findings)
    if latest_yr:
        if latest_yr < yr_now - 2:
            return None
        findings = [f for f in findings if f[0] == latest_yr]

    # Prefer exact total findings over weaker floor matches when they share the latest year.
    exact_vals = {(f[3], f[1]) for f in findings if f[2] == "exact" and f[3] is not None}
    if exact_vals:
        best_score = max(score for _, score in exact_vals)
        top_vals = sorted({val for val, score in exact_vals if score == best_score})
        if len(top_vals) == 1:
            sample = next(f[6] for f in findings if f[2] == "exact" and f[3] == top_vals[0])
            return _make_claim("sec_edgar", "ok", source_url=source_url, count=top_vals[0], raw_text=sample)
        if max(top_vals) < 30 or min(top_vals) >= 30:
            sample = next(f[6] for f in findings if f[2] == "exact" and f[3] == max(top_vals))
            return _make_claim(
                "sec_edgar", "ok", source_url=source_url,
                min_val=min(top_vals), max_val=max(top_vals), raw_text=sample,
            )
        return _make_claim("sec_edgar", "ambiguous", source_url=source_url, raw_text="conflicting_10k_counts")

    bands = sorted({(f[4], f[5]) for f in findings if f[2] == "band"})
    if len(bands) == 1:
        lo, hi = bands[0]
        sample = next(f[6] for f in findings if f[2] == "band")
        return _make_claim("sec_edgar", "ok", source_url=source_url, min_val=lo, max_val=hi, raw_text=sample)
    lo = max(b[0] for b in bands)
    hi = min(b[1] for b in bands)
    if lo <= hi:
        sample = next(f[6] for f in findings if f[2] == "band")
        return _make_claim("sec_edgar", "ok", source_url=source_url, min_val=lo, max_val=hi, raw_text=sample)
    return _make_claim("sec_edgar", "ambiguous", source_url=source_url, raw_text="conflicting_10k_bands")


def lookup_sec_edgar(
    domain,
    company_name="",
    *,
    countries=(),
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    deadline=None,
    sec_tickers_cache=None,
    user_agent=None,
    current_year=None,
    safe_cache=None,
):
    """Look up public US/foreign-issuer employee count from SEC EDGAR 10-K/20-F."""
    yr_now = current_year or date.today().year
    ua = (user_agent or DEFAULT_SEC_USER_AGENT).strip()
    headers = {"User-Agent": ua, "Accept": "application/json,text/html"}

    if isinstance(sec_tickers_cache, dict) and "data" in sec_tickers_cache:
        tickers_data = sec_tickers_cache["data"]
    elif isinstance(sec_tickers_cache, dict) and "error" in sec_tickers_cache:
        err_st, err_detail = sec_tickers_cache["error"]
        return _make_claim("sec_edgar", err_st, source_url=SEC_TICKERS_URL, raw_text=err_detail)
    else:
        st, body, _, detail = _http_fetch(
            SEC_TICKERS_URL,
            session=session,
            fetch_fn=fetch_fn,
            is_safe_url=is_safe_url,
            headers=headers,
            max_bytes=MAX_TICKERS_BYTES,
            expect_json=True,
            allowed_hosts=SEC_ALLOWED_HOSTS,
            deadline=deadline,
            safe_cache=safe_cache,
        )
        if st != "ok":
            if isinstance(sec_tickers_cache, dict) and st != "skipped":
                sec_tickers_cache["error"] = (st, detail)
            return _make_claim("sec_edgar", st, source_url=SEC_TICKERS_URL, raw_text=detail)
        tickers_data = _parse_json_safe(body)
        if tickers_data is None:
            if isinstance(sec_tickers_cache, dict):
                sec_tickers_cache["error"] = ("error", "invalid_tickers_json")
            return _make_claim("sec_edgar", "error", source_url=SEC_TICKERS_URL, raw_text="invalid_tickers_json")
        if isinstance(sec_tickers_cache, dict):
            sec_tickers_cache["data"] = tickers_data

    match, m_status, m_detail = _match_sec_tickers(tickers_data, domain, company_name)
    if m_status != "ok":
        return _make_claim("sec_edgar", m_status, source_url=SEC_TICKERS_URL, raw_text=m_detail)

    cik_num, ticker_title, _ = match
    cik_str = f"{cik_num:010d}"
    sub_url = SEC_SUBMISSIONS_URL.format(cik=cik_str)
    st, sub_body, _, detail = _http_fetch(
        sub_url,
        session=session,
        fetch_fn=fetch_fn,
        is_safe_url=is_safe_url,
        headers=headers,
        max_bytes=MAX_JSON_BYTES,
        expect_json=True,
        allowed_hosts=SEC_ALLOWED_HOSTS,
        deadline=deadline,
        safe_cache=safe_cache,
    )
    if st != "ok":
        return _make_claim("sec_edgar", st, source_url=sub_url, raw_text=detail)
    sub = _parse_json_safe(sub_body)
    if not isinstance(sub, dict):
        return _make_claim("sec_edgar", "error", source_url=sub_url, raw_text="invalid_submissions_json")

    cand_urls = [u for u in (sub.get("website"), sub.get("investorWebsite")) if u]
    cand_country = _sec_country_from_submission(sub)
    sub_name = str(sub.get("name") or ticker_title)
    target_tokens = _name_tokens(company_name or _brand_label(domain), strip_legal=True)
    is_single_token = len(target_tokens) == 1

    ok_match, reason = _entity_matches(
        domain,
        company_name,
        sub_name,
        candidate_urls=cand_urls,
        candidate_country=cand_country,
        target_countries=countries,
        allow_single_token=True,
        require_domain_if_urls=True,
    )
    if not ok_match:
        status = "ambiguous" if "ambiguous" in reason else "not_found"
        return _make_claim("sec_edgar", status, source_url=sub_url, raw_text=reason)

    filing = _pick_sec_annual_filing(sub, yr_now, max_age_years=2)
    if not filing:
        return _make_claim("sec_edgar", "not_found", source_url=sub_url, raw_text="no_recent_10k_or_20f")
    form_type, filing_date, acc_nodash, doc_name = filing
    filing_url = SEC_ARCHIVES_URL.format(cik_num=cik_num, accession=acc_nodash, doc=doc_name)

    st, filing_body, final_url, detail = _http_fetch(
        filing_url,
        session=session,
        fetch_fn=fetch_fn,
        is_safe_url=is_safe_url,
        headers={**headers, "Accept": "text/html,text/plain"},
        max_bytes=MAX_FILING_BYTES,
        allow_truncate=True,
        allowed_hosts=SEC_ALLOWED_HOSTS,
        deadline=deadline,
        safe_cache=safe_cache,
    )
    if st != "ok":
        return _make_claim("sec_edgar", st, source_url=filing_url, raw_text=detail)

    # Single-token company names without a submissions website must mention domain in filing text.
    if is_single_token and not cand_urls:
        clean_dom = _host_without_www(domain)
        dom_re = (
            re.compile(rf"(?<![a-z0-9\-])(?:www\.)?{re.escape(clean_dom)}(?![a-z0-9\-]|\.[a-z0-9])", re.I)
            if clean_dom
            else None
        )
        if not dom_re or not dom_re.search(filing_body):
            return _make_claim(
                "sec_edgar", "ambiguous", source_url=final_url,
                raw_text="single_token_unverified_domain",
            )

    claim = extract_sec_employee_claim(filing_body, current_year=yr_now, source_url=final_url)
    if claim is None:
        return _make_claim(
            "sec_edgar", "not_found", source_url=final_url,
            raw_text=f"{form_type} {filing_date} had no extractable total headcount",
        )
    if claim["status"] == "ok":
        claim["raw_text"] = _truncate(f"{form_type} ({filing_date}): {claim['raw_text']}")
    return claim


def parse_ixbrl_or_accounts_headcount(html_text, *, source="companies_house", source_url=None):
    """Parse average employee count from UK iXBRL or HTML statutory accounts."""
    soup = BeautifulSoup(html_text or "", "html.parser")
    ix_hits = []
    for tag in soup.find_all(re.compile(r"(?:^|:)nonfraction$", re.I)):
        name_attr = str(tag.get("name") or "")
        if "AverageNumberEmployees" not in name_attr and "NumberOfEmployees" not in name_attr:
            continue
        raw_val = tag.get_text(" ", strip=True)
        # Skip nil/empty/zero tags and negative adjustments.
        sign = str(tag.get("sign") or "").strip()
        if sign == "-":
            continue
        val = _normalize_count(raw_val)
        if val is None:
            continue
        scale_raw = str(tag.get("scale") or "").strip()
        if scale_raw:
            try:
                scale_int = int(scale_raw)
                if 0 < scale_int <= 6:
                    scaled = val * (10 ** scale_int)
                    if scaled <= MAX_EMPLOYEES:
                        val = scaled
            except ValueError:
                pass
        ctx = str(tag.get("contextref") or "")
        ix_hits.append((ctx, val, f"{name_attr}: {raw_val}" + (f" (scale={scale_raw})" if scale_raw else "")))

    if ix_hits:
        # Prefer latest year implied by contextRef if present.
        best_yr = -1
        with_yr = []
        for ctx, val, raw in ix_hits:
            years = [int(y) for y in re.findall(r"(?<!\d)(20\d{2})(?:[01]\d[0-3]\d)?(?!\d)", ctx)]
            yr = max(years) if years else 0
            best_yr = max(best_yr, yr)
            with_yr.append((yr, val, raw))
        latest = [item for item in with_yr if item[0] == best_yr]
        vals = sorted({item[1] for item in latest})
        if len(vals) == 1:
            return _make_claim(source, "ok", source_url=source_url, count=vals[0], raw_text=latest[0][2])
        return _make_claim(
            source, "ambiguous", source_url=source_url, raw_text=f"multiple_ixbrl_counts:{vals[:4]}"
        )

    # Fallback: table row or dl pair matching "Average number of employees".
    for row in soup.find_all("tr"):
        cells = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in row.find_all(["th", "td"])]
        if len(cells) < 2 or not _CH_EMP_LABEL_RE.search(cells[0]):
            continue
        for cell in cells[1:]:
            val = _normalize_count(cell)
            if val is not None:
                return _make_claim(source, "ok", source_url=source_url, count=val, raw_text=f"{cells[0]}: {cell}")
    return None


def parse_companies_house_search_html(html_text):
    soup = BeautifulSoup(html_text or "", "html.parser")
    items = []
    for li in soup.select("ul#results li.type-company, li.type-company"):
        link = li.find("a", href=re.compile(r"^/company/[A-Z0-9]{6,10}(?:/)?$", re.I))
        if not link:
            continue
        href = link.get("href", "")
        num = href.rstrip("/").rsplit("/", 1)[-1].upper()
        if not _CH_COMPANY_NUMBER_RE.fullmatch(num):
            continue
        name = re.sub(r"\s+", " ", link.get_text(" ", strip=True))
        full_text = re.sub(r"\s+", " ", li.get_text(" ", strip=True))
        status_el = li.find(class_=re.compile(r"status", re.I))
        status_text = re.sub(r"\s+", " ", status_el.get_text(" ", strip=True)) if status_el else full_text
        items.append({
            "company_number": num,
            "title": name,
            "company_status": "dissolved" if _CH_INACTIVE_STATUS_RE.search(status_text) else "active",
            "address_snippet": full_text,
        })
    return items


def _parse_ch_filing_history_xhtml_url(html_text, base_url=CH_WEB_BASE):
    soup = BeautifulSoup(html_text or "", "html.parser")
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).lower()
        if "xhtml" in txt or "ixbrl" in txt or href.lower().endswith(("format=xhtml", ".xhtml")):
            return urljoin(base_url, href)
    return None


def _select_ch_match(items, domain, company_name, countries):
    matches = []
    brand = _ascii_fold(_brand_label(domain)).lower()
    for item in items or ():
        if not isinstance(item, dict):
            continue
        num = str(item.get("company_number") or "").strip().upper()
        if not _CH_COMPANY_NUMBER_RE.fullmatch(num):
            continue
        status = str(item.get("company_status") or "").strip().lower()
        if status and _CH_INACTIVE_STATUS_RE.search(status):
            continue
        title = str(item.get("title") or "").strip()
        addr = item.get("address") if isinstance(item.get("address"), dict) else {}
        cand_country = addr.get("country") or "GB"
        core_tokens = _name_tokens(title, strip_legal=True)
        domain_single_ok = (
            len(core_tokens) == 1
            and len(core_tokens[0]) >= 4
            and core_tokens[0] == brand
            and _host_without_www(domain).endswith(".uk")
        )
        ok, _ = _entity_matches(
            domain,
            company_name,
            title,
            candidate_country=cand_country,
            target_countries=countries or ("GB",),
            allow_single_token=domain_single_ok,
        )
        if ok:
            matches.append((num, title))
    if not matches:
        return None, "not_found", "no_companies_house_match"
    if len(matches) > 1:
        return None, "ambiguous", f"multiple_ch_matches:{len(matches)}"
    return matches[0], "ok", ""


def lookup_companies_house(
    domain,
    company_name="",
    *,
    countries=(),
    api_key=None,
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    deadline=None,
    safe_cache=None,
):
    """Look up UK company average employee count from Companies House iXBRL accounts."""
    query = (company_name or _brand_label(domain)).strip()
    if len(query) < 2:
        return _make_claim("companies_house", "skipped", raw_text="missing_query")

    if api_key:
        token = base64.b64encode(f"{api_key}:".encode("utf-8")).decode("ascii")
        api_headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Authorization": f"Basic {token}",
            "Accept": "application/json",
        }
        search_url = f"{CH_API_BASE}/search/companies?q={quote(query)}&items_per_page=5"
        st, body, _, detail = _http_fetch(
            search_url,
            session=session,
            fetch_fn=fetch_fn,
            is_safe_url=is_safe_url,
            headers=api_headers,
            max_bytes=MAX_JSON_BYTES,
            expect_json=True,
            allowed_hosts=CH_ALLOWED_HOSTS,
            deadline=deadline,
            safe_cache=safe_cache,
        )
        if st != "ok":
            return _make_claim("companies_house", st, source_url=search_url, raw_text=detail)
        data = _parse_json_safe(body)
        if not isinstance(data, dict):
            return _make_claim("companies_house", "error", source_url=search_url, raw_text="invalid_ch_json")
        match, m_st, m_detail = _select_ch_match(data.get("items") or [], domain, company_name, countries)
        if m_st != "ok":
            return _make_claim("companies_house", m_st, source_url=search_url, raw_text=m_detail)
        comp_num, _ = match
        profile_url = f"{CH_WEB_BASE}/company/{comp_num}"
        fh_url = f"{CH_API_BASE}/company/{comp_num}/filing-history?category=accounts&items_per_page=3"
        st, fh_body, _, detail = _http_fetch(
            fh_url,
            session=session,
            fetch_fn=fetch_fn,
            is_safe_url=is_safe_url,
            headers=api_headers,
            max_bytes=MAX_JSON_BYTES,
            expect_json=True,
            allowed_hosts=CH_ALLOWED_HOSTS,
            deadline=deadline,
            safe_cache=safe_cache,
        )
        if st != "ok":
            return _make_claim("companies_house", st, source_url=profile_url, raw_text=detail)
        fh_data = _parse_json_safe(fh_body)
        for item in (fh_data.get("items") or []) if isinstance(fh_data, dict) else ():
            meta_url = ((item.get("links") or {}).get("document_metadata") or "").strip()
            if not meta_url:
                continue
            st, meta_body, _, _ = _http_fetch(
                meta_url,
                session=session,
                fetch_fn=fetch_fn,
                is_safe_url=is_safe_url,
                headers=api_headers,
                max_bytes=MAX_JSON_BYTES,
                expect_json=True,
                allowed_hosts=CH_ALLOWED_HOSTS,
                deadline=deadline,
                safe_cache=safe_cache,
            )
            if st != "ok":
                if st in ("blocked", "rate_limited"):
                    return _make_claim("companies_house", st, source_url=profile_url, raw_text=st)
                continue
            meta = _parse_json_safe(meta_body)
            resources = (meta.get("resources") or {}) if isinstance(meta, dict) else {}
            if "application/xhtml+xml" not in resources:
                continue
            doc_url = ((meta.get("links") or {}).get("document") or "").strip()
            if not doc_url:
                continue
            doc_url = urljoin(meta_url, doc_url)
            st, xhtml_body, _, detail = _http_fetch(
                doc_url,
                session=session,
                fetch_fn=fetch_fn,
                is_safe_url=is_safe_url,
                headers={**api_headers, "Accept": "application/xhtml+xml,text/html"},
                max_bytes=MAX_FILING_BYTES,
                allowed_hosts=CH_ALLOWED_HOSTS,
                extra_host_re=_CH_DOC_REDIRECT_HOST_RE,
                deadline=deadline,
                safe_cache=safe_cache,
            )
            if st in ("blocked", "rate_limited"):
                return _make_claim("companies_house", st, source_url=profile_url, raw_text=detail)
            if st != "ok":
                continue
            claim = parse_ixbrl_or_accounts_headcount(xhtml_body, source="companies_house", source_url=profile_url)
            if claim is not None:
                return claim
        return _make_claim("companies_house", "not_found", source_url=profile_url, raw_text="no_ixbrl_employee_count")

    # Public web fallback (no API key).
    web_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "text/html"}
    search_url = f"{CH_WEB_BASE}/search/companies?q={quote(query)}"
    st, body, _, detail = _http_fetch(
        search_url,
        session=session,
        fetch_fn=fetch_fn,
        is_safe_url=is_safe_url,
        headers=web_headers,
        max_bytes=MAX_HTML_BYTES,
        allowed_hosts=CH_ALLOWED_HOSTS,
        deadline=deadline,
        safe_cache=safe_cache,
    )
    if st != "ok":
        return _make_claim("companies_house", st, source_url=search_url, raw_text=detail)
    items = parse_companies_house_search_html(body)
    match, m_st, m_detail = _select_ch_match(items, domain, company_name, countries)
    if m_st != "ok":
        return _make_claim("companies_house", m_st, source_url=search_url, raw_text=m_detail)
    comp_num, _ = match
    profile_url = f"{CH_WEB_BASE}/company/{comp_num}"
    fh_url = f"{profile_url}/filing-history?filter=accounts"
    st, fh_body, _, detail = _http_fetch(
        fh_url,
        session=session,
        fetch_fn=fetch_fn,
        is_safe_url=is_safe_url,
        headers=web_headers,
        max_bytes=MAX_HTML_BYTES,
        allowed_hosts=CH_ALLOWED_HOSTS,
        deadline=deadline,
        safe_cache=safe_cache,
    )
    if st != "ok":
        return _make_claim("companies_house", st, source_url=profile_url, raw_text=detail)
    xhtml_url = _parse_ch_filing_history_xhtml_url(fh_body)
    if not xhtml_url:
        return _make_claim("companies_house", "not_found", source_url=profile_url, raw_text="no_xhtml_accounts_link")
    st, xhtml_body, _, detail = _http_fetch(
        xhtml_url,
        session=session,
        fetch_fn=fetch_fn,
        is_safe_url=is_safe_url,
        headers={**web_headers, "Accept": "application/xhtml+xml,text/html"},
        max_bytes=MAX_FILING_BYTES,
        allowed_hosts=CH_ALLOWED_HOSTS,
        extra_host_re=_CH_DOC_REDIRECT_HOST_RE,
        deadline=deadline,
        safe_cache=safe_cache,
    )
    if st != "ok":
        return _make_claim("companies_house", st, source_url=profile_url, raw_text=detail)
    claim = parse_ixbrl_or_accounts_headcount(xhtml_body, source="companies_house", source_url=profile_url)
    return claim or _make_claim("companies_house", "not_found", source_url=profile_url, raw_text="no_employee_row")


def _parse_nordic_emp_value(raw):
    if raw is None or isinstance(raw, bool):
        return None, None, None
    if isinstance(raw, (int, float)):
        val = _normalize_count(raw)
        return (val, None, None) if val else (None, None, None)
    text = re.sub(r"[\u00a0\u202f]+", " ", str(raw)).strip()
    if not text or text in {"-", "–", "—", "0", "n/a", "N/A"}:
        return None, None, None
    m_range = re.fullmatch(
        r"(\d[\d\s,]{0,9})\s*(?:[-–—]|till|til|to)\s*(\d[\d\s,]{0,9})",
        text,
        re.I,
    )
    if m_range:
        band = _normalize_band(m_range.group(1), m_range.group(2))
        return (None, band[0], band[1]) if band else (None, None, None)
    m_floor = re.fullmatch(r"(?:>|>=|över|over|mer\s+än|mer\s+enn)?\s*(\d[\d\s,]{0,9})\s*\+?", text, re.I)
    if m_floor and ("+" in text or text.startswith(">") or re.match(r"^(?:över|over|mer\s)", text, re.I)):
        lo = _normalize_count(m_floor.group(1))
        return (None, lo, MAX_EMPLOYEES) if lo else (None, None, None)
    val = _normalize_count(text)
    return (val, None, None) if val else (None, None, None)


_NORDIC_COMPANY_CONTAINER_KEYS = frozenset({
    "company", "companyinfo", "companydata", "entity", "organization", "organisation",
    "profile", "companyprofile",
})
_NORDIC_PREFERRED_NAME_KEYS = frozenset({"legalname", "companyname", "bolagsnamn", "firmanavn"})


def _walk_next_data_nordic(obj, out, depth=0, is_group=False, year_hint=0, in_company=False):
    if depth > 12:
        return
    if isinstance(obj, dict):
        local_yr = year_hint
        for yk in ("year", "fiscalYear", "period", "accountingYear", "bokslut"):
            yv = obj.get(yk)
            if yv is not None:
                ym = _SEC_YEAR_RE.search(str(yv))
                if ym:
                    local_yr = max(local_yr, int(ym.group(1)))
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _NORDIC_NAME_KEYS and isinstance(v, str) and v.strip() and (in_company or depth <= 3):
                score = (0 if in_company else 1, 0 if kl in _NORDIC_PREFERRED_NAME_KEYS else 1, depth)
                if score < out.get("_name_score", (99, 99, 99)):
                    out["name"] = v.strip()
                    out["_name_score"] = score
            elif kl in _NORDIC_WEBSITE_KEYS and isinstance(v, str) and _is_official_company_url(v):
                out["websites"].append(v.strip())
            elif depth <= 3 and kl in _NORDIC_STATUS_KEYS and isinstance(v, str) and v.strip() and not out["status"]:
                out["status"] = v.strip()
            elif kl in _NORDIC_EMP_KEYS:
                parsed = _parse_nordic_emp_value(v)
                if any(x is not None for x in parsed):
                    bucket = "group_emps" if is_group else "entity_emps"
                    out[bucket].append((local_yr, parsed, f"{k}={v}"))
            elif isinstance(v, (dict, list)):
                next_group = is_group or any(gk.lower() == kl for gk in _NORDIC_GROUP_KEYS)
                next_company = in_company or (depth <= 2 and kl in _NORDIC_COMPANY_CONTAINER_KEYS)
                _walk_next_data_nordic(
                    v, out, depth + 1, is_group=next_group, year_hint=local_yr, in_company=next_company
                )
    elif isinstance(obj, list):
        for item in obj[:25]:
            _walk_next_data_nordic(
                item, out, depth + 1, is_group=is_group, year_hint=year_hint, in_company=in_company
            )


def _parse_nordic_company_html(html_text, *, registry_name, source_url=None, country="SE"):
    """Parse Swedish/Norwegian registry company page (__NEXT_DATA__ or visible tables)."""
    soup = BeautifulSoup(html_text or "", "html.parser")
    info = {
        "name": "",
        "websites": [],
        "status": "",
        "group_emps": [],
        "entity_emps": [],
        "country": country,
        "registry": registry_name,
    }
    next_tag = soup.find("script", id="__NEXT_DATA__")
    if next_tag and next_tag.string:
        data = _parse_json_safe(next_tag.string)
        if isinstance(data, dict):
            page_props = ((data.get("props") or {}).get("pageProps")) or data
            _walk_next_data_nordic(page_props, info)

    if not info["name"]:
        h1 = soup.find("h1")
        if h1:
            info["name"] = re.sub(r"\s+", " ", h1.get_text(" ", strip=True))

    # Visible tables and dl pairs.
    for row in soup.find_all("tr"):
        cells = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in row.find_all(["th", "td"])]
        if len(cells) >= 2 and _NORDIC_EMP_LABEL_RE.fullmatch(cells[0]):
            parsed = _parse_nordic_emp_value(cells[1])
            if any(x is not None for x in parsed):
                info["entity_emps"].append((0, parsed, f"{cells[0]}: {cells[1]}"))
        if len(cells) >= 2 and re.fullmatch(r"(?:hemsida|webbplats|hjemmeside|internett|status|bolagsstatus)", cells[0], re.I):
            if "status" in cells[0].lower() and not info["status"]:
                info["status"] = cells[1]
            elif _is_official_company_url(cells[1]):
                info["websites"].append(cells[1])

    for dl in soup.find_all("dl"):
        dts = dl.find_all("dt")
        dds = dl.find_all("dd")
        for dt, dd in zip(dts, dds):
            label = re.sub(r"\s+", " ", dt.get_text(" ", strip=True))
            val = re.sub(r"\s+", " ", dd.get_text(" ", strip=True))
            if _NORDIC_EMP_LABEL_RE.fullmatch(label):
                parsed = _parse_nordic_emp_value(val)
                if any(x is not None for x in parsed):
                    info["entity_emps"].append((0, parsed, f"{label}: {val}"))
            elif re.fullmatch(r"(?:hemsida|webbplats|hjemmeside|internett)", label, re.I) and _is_official_company_url(val):
                info["websites"].append(val)
            elif re.fullmatch(r"(?:status|bolagsstatus)", label, re.I) and not info["status"]:
                info["status"] = val

    # Capture official website links marked with rel/class/label hints.
    for a in soup.find_all("a", href=True):
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).lower()
        href = a["href"].strip()
        if href.startswith(("http://", "https://")) and _is_official_company_url(href) and any(
            kw in txt for kw in ("hemsida", "webbplats", "hjemmeside", "website", "besök hemsida")
        ):
            info["websites"].append(href)

    info["websites"] = list(dict.fromkeys(info["websites"]))
    info["source_url"] = source_url
    return info


def parse_allabolag_company_html(html_text, *, source_url=None):
    return _parse_nordic_company_html(html_text, registry_name="allabolag.se", source_url=source_url, country="SE")


def parse_proff_company_html(html_text, *, source_url=None, country="SE"):
    reg = "proff.no" if country == "NO" else "proff.se"
    return _parse_nordic_company_html(html_text, registry_name=reg, source_url=source_url, country=country)


def parse_bolagsfakta_company_html(html_text, *, source_url=None):
    return _parse_nordic_company_html(html_text, registry_name="bolagsfakta.se", source_url=source_url, country="SE")


def _parse_nordic_search_links(html_text, base_url, href_pattern):
    soup = BeautifulSoup(html_text or "", "html.parser")
    results = []
    seen = set()
    base_host = _extract_host(base_url)
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href_pattern.search(href):
            continue
        full_url = urljoin(base_url, href)
        if _extract_host(full_url) != base_host or full_url in seen:
            continue
        name = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not name or len(name) < 2:
            continue
        seen.add(full_url)
        results.append({"name": name, "url": full_url})
    return results


def _historical_floor(lower):
    """Conservative routing floor for 3-5 yr old large disclosures without risking conflicts."""
    return 301 if lower >= 1000 else 30


def _nordic_info_to_claim(info, domain, company_name, countries, *, current_year=None):
    yr_now = current_year or date.today().year
    if info.get("status") and _NORDIC_INACTIVE_STATUS_RE.search(info["status"]):
        return _make_claim("nordic_registry", "not_found", source_url=info.get("source_url"), raw_text="inactive_entity")
    ok, reason = _entity_matches(
        domain,
        company_name,
        info.get("name", ""),
        candidate_urls=info.get("websites", ()),
        candidate_country=info.get("country"),
        target_countries=countries,
        allow_single_token=bool(info.get("websites")),
        require_domain_if_urls=True,
    )
    if not ok:
        status = "ambiguous" if "ambiguous" in reason else "not_found"
        return _make_claim("nordic_registry", status, source_url=info.get("source_url"), raw_text=reason)

    # Prefer consolidated group count (koncern/konsern) over single legal entity, newest year first.
    chosen = list(info.get("group_emps") or info.get("entity_emps") or [])
    if not chosen:
        return _make_claim(
            "nordic_registry", "not_found", source_url=info.get("source_url"),
            raw_text=f"{info.get('registry')}: no employee figure",
        )
    chosen.sort(key=lambda item: item[0], reverse=True)
    emp_yr, (exact, lo, hi), raw_label = chosen[0]
    prefix = f"{info.get('registry')}: "
    if emp_yr:
        if emp_yr > yr_now:
            return _make_claim("nordic_registry", "not_found", source_url=info.get("source_url"), raw_text=f"future_year:{emp_yr}")
        if emp_yr < yr_now - 3:
            lower = exact if exact is not None else lo
            if emp_yr >= yr_now - 5 and lower is not None and lower >= 200:
                return _make_claim(
                    "nordic_registry", "ok", source_url=info.get("source_url"),
                    min_val=_historical_floor(lower), max_val=MAX_EMPLOYEES, raw_text=f"{prefix}historical ({emp_yr}): {raw_label}",
                )
            return _make_claim("nordic_registry", "not_found", source_url=info.get("source_url"), raw_text=f"stale_year:{emp_yr}")
    if exact is not None:
        return _make_claim(
            "nordic_registry", "ok", source_url=info.get("source_url"),
            count=exact, raw_text=prefix + raw_label,
        )
    return _make_claim(
        "nordic_registry", "ok", source_url=info.get("source_url"),
        min_val=lo, max_val=hi, raw_text=prefix + raw_label,
    )


def lookup_nordic_registry(
    domain,
    company_name="",
    *,
    countries=(),
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    deadline=None,
    current_year=None,
    safe_cache=None,
):
    """Look up Swedish/Norwegian employers via allabolag.se, proff.se/no, bolagsfakta.se."""
    query = (company_name or _brand_label(domain)).strip()
    if len(query) < 2:
        return _make_claim("nordic_registry", "skipped", raw_text="missing_query")

    norm_c = _normalize_countries(countries)
    host = _host_without_www(domain)
    want_no = "NO" in norm_c or host.endswith(".no")
    want_se = "SE" in norm_c or host.endswith(".se") or not want_no

    registries = []
    if want_se:
        registries.append((
            "allabolag.se",
            f"https://www.allabolag.se/what/{quote(query)}",
            re.compile(r"/\d{10}/[a-z0-9\-]+", re.I),
            parse_allabolag_company_html,
            "SE",
        ))
        registries.append((
            "proff.se",
            f"https://www.proff.se/branschs%C3%B6k?q={quote(query)}",
            re.compile(r"/foretag/", re.I),
            lambda h, source_url=None: parse_proff_company_html(h, source_url=source_url, country="SE"),
            "SE",
        ))
        registries.append((
            "bolagsfakta.se",
            f"https://www.bolagsfakta.se/sok/{quote(query)}",
            re.compile(r"/\d{10}-", re.I),
            parse_bolagsfakta_company_html,
            "SE",
        ))
    if want_no:
        registries.append((
            "proff.no",
            f"https://www.proff.no/bransjes%C3%B8k?q={quote(query)}",
            re.compile(r"/selskap/", re.I),
            lambda h, source_url=None: parse_proff_company_html(h, source_url=source_url, country="NO"),
            "NO",
        ))

    headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "text/html"}
    last_status = "not_found"
    last_url = None
    last_detail = "no_nordic_match"
    blocked_count = 0
    tried_count = 0

    for reg_name, search_url, link_re, parser, reg_country in registries:
        if deadline is not None and time.monotonic() >= deadline:
            break
        tried_count += 1
        st, search_body, final_search_url, detail = _http_fetch(
            search_url,
            session=session,
            fetch_fn=fetch_fn,
            is_safe_url=is_safe_url,
            headers=headers,
            max_bytes=MAX_HTML_BYTES,
            allowed_hosts=NORDIC_ALLOWED_HOSTS,
            deadline=deadline,
            safe_cache=safe_cache,
        )
        if st != "ok":
            if st in ("blocked", "rate_limited"):
                blocked_count += 1
            last_status, last_url, last_detail = st, search_url, f"{reg_name}:{detail}"
            continue

        links = _parse_nordic_search_links(search_body, final_search_url, link_re)
        if not links:
            last_status, last_url, last_detail = "not_found", final_search_url, f"{reg_name}:no_results"
            continue

        # Prefer exact normalized core name matches (e.g. "AFRY AB" over "AFRY Infrastructure AB").
        target_tokens = _name_tokens(company_name or _brand_label(domain), strip_legal=True)
        exact_links = [lk for lk in links if _name_tokens(lk["name"], strip_legal=True) == target_tokens]
        if not exact_links:
            last_status, last_url, last_detail = "not_found", final_search_url, f"{reg_name}:homonym_filtered"
            continue
        if len(exact_links) > 1:
            last_status, last_url, last_detail = "ambiguous", final_search_url, f"{reg_name}:multiple_exact"
            continue

        comp_url = exact_links[0]["url"]
        st, comp_body, final_comp_url, detail = _http_fetch(
            comp_url,
            session=session,
            fetch_fn=fetch_fn,
            is_safe_url=is_safe_url,
            headers=headers,
            max_bytes=MAX_HTML_BYTES,
            allowed_hosts=NORDIC_ALLOWED_HOSTS,
            deadline=deadline,
            safe_cache=safe_cache,
        )
        if st != "ok":
            if st in ("blocked", "rate_limited"):
                blocked_count += 1
            last_status, last_url, last_detail = st, comp_url, f"{reg_name}:{detail}"
            continue

        info = parser(comp_body, source_url=final_comp_url)
        claim = _nordic_info_to_claim(
            info, domain, company_name, norm_c or {reg_country}, current_year=current_year
        )
        if claim["status"] == "ok":
            return claim
        last_status, last_url, last_detail = claim["status"], claim["source_url"], claim["raw_text"]

    if tried_count and blocked_count == tried_count:
        return _make_claim("nordic_registry", last_status, source_url=last_url, raw_text=last_detail)
    return _make_claim("nordic_registry", last_status, source_url=last_url, raw_text=last_detail)


def _extract_infobox_templates(wikitext):
    """Brace-depth-aware extractor for company infobox templates."""
    header_re = re.compile(
        r"\{\{\s*(?:Infobox\s+(?:company|organization|organisation|airline|bank|software|website)|"
        r"F[oö]retagsfakta|Infoboks\s+selskap)\b",
        re.I,
    )
    results = []
    pos = 0
    while True:
        m = header_re.search(wikitext or "", pos)
        if not m:
            break
        start = m.start()
        depth = 0
        i = start
        end = len(wikitext)
        while i < len(wikitext) - 1:
            pair = wikitext[i:i + 2]
            if pair == "{{":
                depth += 1
                i += 2
                continue
            if pair == "}}":
                depth -= 1
                i += 2
                if depth == 0:
                    end = i
                    break
                continue
            i += 1
        results.append(wikitext[start:end])
        pos = max(end, m.end() + 1)
    return results


def _parse_infobox_fields(template_text):
    """Split top-level '| key = value' fields ignoring nested {{...}} and [[...]]."""
    inner = template_text.strip()
    if inner.startswith("{{") and inner.endswith("}}"):
        inner = inner[2:-2]
    fields = {}
    parts = []
    buf = []
    brace_depth = 0
    bracket_depth = 0
    i = 0
    while i < len(inner):
        pair = inner[i:i + 2]
        if pair == "{{":
            brace_depth += 1
            buf.append(pair)
            i += 2
            continue
        if pair == "}}":
            brace_depth = max(0, brace_depth - 1)
            buf.append(pair)
            i += 2
            continue
        if pair == "[[":
            bracket_depth += 1
            buf.append(pair)
            i += 2
            continue
        if pair == "]]":
            bracket_depth = max(0, bracket_depth - 1)
            buf.append(pair)
            i += 2
            continue
        if inner[i] == "|" and brace_depth == 0 and bracket_depth == 0:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(inner[i])
        i += 1
    parts.append("".join(buf))

    for part in parts[1:]:
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = re.sub(r"\s+", "_", k.strip().lower())
        if key:
            fields[key] = v.strip()
    return fields


def _extract_wiki_urls(raw_val):
    cleaned = re.sub(r"<!--.*?-->", " ", str(raw_val or ""), flags=re.S)
    cleaned = re.sub(r"<ref[^>]*>.*?</ref>|<ref[^>]*/?>", " ", cleaned, flags=re.I | re.S)
    urls = []
    for m in re.finditer(r"\{\{\s*(?:url|official\s+website)\s*\|\s*(?:1=)?([^|}\]]+)", cleaned, re.I):
        cand = m.group(1).strip()
        if _is_official_company_url(cand):
            urls.append(cand)
    for m in re.finditer(r"https?://[^\s|\[\]{}<>\"']+", cleaned, re.I):
        cand = m.group(0).rstrip(".,;)")
        if _is_official_company_url(cand):
            urls.append(cand)
    bare = re.sub(r"\{\{[^}]*\}\}", " ", cleaned)
    for m in re.finditer(r"\b(?:www\.)?[a-z0-9\-]+\.[a-z]{2,}(?:\.[a-z]{2})?\b", bare, re.I):
        cand = m.group(0)
        if _is_official_company_url(cand) and not cand.lower().endswith((".svg", ".png", ".jpg")):
            urls.append(cand)
    return list(dict.fromkeys(urls))


def _clean_wikitext_value(raw_val):
    val = str(raw_val or "")
    val = re.sub(r"<!--.*?-->", " ", val, flags=re.S)
    val = re.sub(r"<ref[^>]*>.*?</ref>|<ref[^>]*/?>", " ", val, flags=re.I | re.S)
    val = re.sub(r"\{\{\s*(?:increase|decrease|steady|up|down|cite\s+[^}]*|efn\|[^}]*|sfn\|[^}]*)\s*\}\}", " ", val, flags=re.I)
    val = re.sub(r"\{\{\s*(?:nbsp|thinsp|sp)\s*\}\}", " ", val, flags=re.I)
    val = re.sub(r"\{\{\s*(?:endash|ndash|mdash|spaced\s+ndash)\s*\}\}", "-", val, flags=re.I)
    val = re.sub(r"\{\{\s*as\s+of\s*\|\s*(\d{4})(?:\|[^}]*)?\}\}", r"(\1)", val, flags=re.I)
    for _ in range(3):
        val = re.sub(r"\{\{\s*(?:nowrap|circa|approx|formatnum|small|val)\s*[:|]\s*([^{}|]+)(?:\|[^{}]*)?\}\}", r"\1", val, flags=re.I)
    val = re.sub(r"\{\{[^{}]*\}\}", " ", val)
    val = re.sub(r"\[\[[^\]|]+\|([^\]]+)\]\]", r"\1", val)
    val = re.sub(r"\[\[([^\]]+)\]\]", r"\1", val)
    val = html_lib.unescape(val)
    val = val.replace("\u00a0", " ").replace("\u202f", " ")
    return val.strip()


_WIKI_REGIONAL_RE = re.compile(
    r"\b(?:in\s+)?(?:the\s+)?(?:us|u\.s\.|usa|uk|u\.k\.|eu|europe|north\s+america|"
    r"asia|germany|sweden|norway|denmark|finland|france|india|china|japan|canada|australia)\b",
    re.I,
)
_WIKI_GLOBAL_RE = re.compile(r"\b(?:worldwide|globally|global|total)\b", re.I)


def _parse_single_wiki_emp_entry(entry_text, fallback_year=0):
    text = re.sub(r"\s+", " ", entry_text or "").strip()
    if not text:
        return None
    if _WIKI_REGIONAL_RE.search(text) and not _WIKI_GLOBAL_RE.search(text):
        return None
    if _WIKI_REGIONAL_RE.search(text) and _WIKI_GLOBAL_RE.search(text):
        # e.g. "450 (2024) in Sweden, 1,200 (2024) worldwide": prefer global/total clause.
        subparts = [p.strip() for p in re.split(r";|,(?!\d{3}\b)\s+", text) if p.strip()]
        has_regional_only = any(_WIKI_REGIONAL_RE.search(p) and not _WIKI_GLOBAL_RE.search(p) for p in subparts)
        global_parts = [p for p in subparts if _WIKI_GLOBAL_RE.search(p) and re.search(r"\d", p)]
        if len(subparts) > 1 and has_regional_only and global_parts:
            return _parse_single_wiki_emp_entry(global_parts[0], fallback_year=fallback_year)
        if has_regional_only and not global_parts:
            return None
    years = [int(y) for y in _SEC_YEAR_RE.findall(text)]
    yr = max(years) if years else fallback_year
    # Strip trailing parenthetical years/notes after capturing year.
    core = re.sub(r"\([^)]*\)", " ", text)
    core = re.sub(r"\b(?:employees|people|staff|worldwide|globally|full[- ]time|ftes?|total)\b", " ", core, flags=re.I)
    core = re.sub(r"\s+", " ", core).strip(" ,;:")

    m_range = re.search(
        rf"(?<!\d){_NUMBER_TOKEN}\s*(?:[-–—]|to)\s*{_NUMBER_TOKEN}(?!\d)",
        core,
        re.I,
    )
    if m_range:
        band = _normalize_band(m_range.group(1), m_range.group(2))
        if band:
            return (yr, "band", None, band[0], band[1], text)
        return None

    m_under = re.search(rf"(?:<\s*|under\s+|fewer\s+than\s+|less\s+than\s+){_NUMBER_TOKEN}", core, re.I)
    if m_under:
        hi_raw = _normalize_count(m_under.group(1))
        if hi_raw and hi_raw > 1:
            return (yr, "band", None, 1, hi_raw - 1, text)
        return None

    m_floor = re.search(
        rf"(?:>\s*|>=?\s*|over\s+|more\s+than\s+|at\s+least\s+){_NUMBER_TOKEN}|{_NUMBER_TOKEN}\s*\+",
        core,
        re.I,
    )
    if m_floor:
        lo = _normalize_count(m_floor.group(1) or m_floor.group(2))
        if lo:
            return (yr, "band", None, lo, MAX_EMPLOYEES, text)
        return None

    m_k = re.search(rf"(?:c\.|ca\.?|approx\.?|approximately|~)?\s*{_THOUSAND_TOKEN}", core, re.I)
    if m_k:
        val = _parse_sec_number(m_k.group(1), is_thousand=True)
        if val:
            return (yr, "exact", val, None, None, text)
        return None

    m_exact = re.search(rf"(?:c\.|ca\.?|approx\.?|approximately|~)?\s*{_NUMBER_TOKEN}", core, re.I)
    if m_exact:
        val = _normalize_count(m_exact.group(1))
        if val:
            return (yr, "exact", val, None, None, text)
    return None


def parse_wikipedia_infobox_headcount(
    wikitext,
    domain,
    company_name="",
    *,
    source_url=None,
    current_year=None,
):
    """Verify company infobox official website and extract non-stale headcount."""
    yr_now = current_year or date.today().year
    templates = _extract_infobox_templates(wikitext)
    if not templates:
        return _make_claim("wikipedia", "not_found", source_url=source_url, raw_text="no_company_infobox")

    fields = _parse_infobox_fields(templates[0])
    urls = []
    for k in ("website", "url", "homepage", "hemsida", "nettsted"):
        if fields.get(k):
            urls.extend(_extract_wiki_urls(fields[k]))
    cand_name = _clean_wikitext_value(fields.get("name") or fields.get("namn") or company_name)
    ok, reason = _entity_matches(
        domain,
        company_name,
        cand_name,
        candidate_urls=urls,
        require_domain=True,
    )
    if not ok:
        return _make_claim("wikipedia", "not_found", source_url=source_url, raw_text=reason)

    raw_emp = ""
    for k in ("num_employees", "employees", "anställda", "antal_anställda", "ansatte", "antall_ansatte"):
        if fields.get(k):
            raw_emp = fields[k]
            break
    if not raw_emp:
        return _make_claim("wikipedia", "not_found", source_url=source_url, raw_text="no_num_employees_field")

    year_field = fields.get("num_employees_year") or fields.get("employees_year") or ""
    ym = _SEC_YEAR_RE.search(_clean_wikitext_value(year_field))
    fallback_year = int(ym.group(1)) if ym else 0

    cleaned_full = _clean_wikitext_value(raw_emp)
    parts = [p.strip() for p in re.split(r"<br\s*/?>|\n+|;", cleaned_full, flags=re.I) if p.strip()]
    entries = []
    for part in parts:
        parsed = _parse_single_wiki_emp_entry(part, fallback_year=fallback_year)
        if parsed is not None:
            entries.append(parsed)
    if not entries:
        return _make_claim("wikipedia", "not_found", source_url=source_url, raw_text=f"unparsed:{cleaned_full}")

    latest_yr = max(e[0] for e in entries)
    if latest_yr:
        if latest_yr > yr_now:
            return _make_claim(
                "wikipedia", "not_found", source_url=source_url,
                raw_text=f"future_year:{latest_yr}",
            )
        if latest_yr < yr_now - 2:
            # 3-5 yr old disclosures for large employers (>=200) yield a conservative
            # routing floor (30+) rather than silently staying unknown (see Vestas/Orsted).
            stale_entries = [e for e in entries if e[0] == latest_yr]
            if latest_yr >= yr_now - 5:
                lower_bounds = [e[2] if e[1] == "exact" else e[3] for e in stale_entries]
                lower_bounds = [v for v in lower_bounds if v is not None]
                if lower_bounds and min(lower_bounds) >= 200:
                    return _make_claim(
                        "wikipedia",
                        "ok",
                        source_url=source_url,
                        min_val=_historical_floor(min(lower_bounds)),
                        max_val=MAX_EMPLOYEES,
                        raw_text=f"historical ({latest_yr}): {stale_entries[0][5]}",
                    )
            return _make_claim(
                "wikipedia", "not_found", source_url=source_url,
                raw_text=f"stale_year:{latest_yr}",
            )
        entries = [e for e in entries if e[0] == latest_yr]

    if len(entries) == 1:
        _, kind, exact, lo, hi, raw = entries[0]
        if kind == "exact":
            return _make_claim("wikipedia", "ok", source_url=source_url, count=exact, raw_text=raw)
        return _make_claim("wikipedia", "ok", source_url=source_url, min_val=lo, max_val=hi, raw_text=raw)

    # Multiple undated/same-year entries: avoid picking an arbitrary one.
    if all(e[1] == "exact" for e in entries):
        vals = sorted({e[2] for e in entries})
        if len(vals) == 1:
            return _make_claim("wikipedia", "ok", source_url=source_url, count=vals[0], raw_text=entries[0][5])
        if max(vals) < 30 or min(vals) >= 30:
            return _make_claim(
                "wikipedia", "ok", source_url=source_url,
                min_val=min(vals), max_val=max(vals), raw_text=cleaned_full,
            )
    return _make_claim("wikipedia", "ambiguous", source_url=source_url, raw_text=f"conflicting_entries:{cleaned_full}")


def lookup_wikipedia(
    domain,
    company_name="",
    *,
    countries=(),
    langs=None,
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    deadline=None,
    current_year=None,
    safe_cache=None,
):
    """Look up verified company headcount via Wikipedia REST summary + MediaWiki wikitext."""
    query = (company_name or _brand_label(domain)).strip()
    if len(query) < 2:
        return _make_claim("wikipedia", "skipped", raw_text="missing_query")

    norm_c = _normalize_countries(countries)
    host = _host_without_www(domain)
    if langs is None:
        use_langs = ["en"]
        if "SE" in norm_c or host.endswith(".se"):
            use_langs.append("sv")
        if "NO" in norm_c or host.endswith(".no"):
            use_langs.append("no")
        if "DE" in norm_c or host.endswith(".de"):
            use_langs.append("de")
        if "FR" in norm_c or host.endswith(".fr"):
            use_langs.append("fr")
    else:
        use_langs = [lg for lg in langs if lg in WIKI_ALLOWED_LANGS]
    if not use_langs:
        return _make_claim("wikipedia", "skipped", raw_text="no_supported_langs")

    headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"}
    last_status = "not_found"
    last_url = None
    last_detail = "no_wiki_match"

    for lang in use_langs:
        if deadline is not None and time.monotonic() >= deadline:
            break
        api_url = (
            f"https://{lang}.wikipedia.org/w/api.php"
            f"?action=query&list=search&srsearch={quote(query)}&srlimit=3&format=json&formatversion=2"
        )
        st, body, _, detail = _http_fetch(
            api_url,
            session=session,
            fetch_fn=fetch_fn,
            is_safe_url=is_safe_url,
            headers=headers,
            max_bytes=MAX_JSON_BYTES,
            expect_json=True,
            allowed_hosts=WIKI_ALLOWED_HOSTS,
            deadline=deadline,
            safe_cache=safe_cache,
        )
        if st != "ok":
            last_status, last_url, last_detail = st, api_url, detail
            if st in ("blocked", "rate_limited"):
                return _make_claim("wikipedia", st, source_url=api_url, raw_text=detail)
            continue
        search_data = _parse_json_safe(body)
        hits = ((search_data or {}).get("query") or {}).get("search") or [] if isinstance(search_data, dict) else []
        for hit in hits[:(3 if lang == "en" else 2)]:
            title = str(hit.get("title") or "").strip()
            if not title:
                continue
            sum_url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{quote(title.replace(' ', '_'), safe='()')}"
            st_s, sum_body, _, detail_s = _http_fetch(
                sum_url,
                session=session,
                fetch_fn=fetch_fn,
                is_safe_url=is_safe_url,
                headers=headers,
                max_bytes=MAX_JSON_BYTES,
                expect_json=True,
                allowed_hosts=WIKI_ALLOWED_HOSTS,
                deadline=deadline,
                safe_cache=safe_cache,
            )
            if st_s in ("blocked", "rate_limited"):
                return _make_claim("wikipedia", st_s, source_url=sum_url, raw_text=detail_s)
            if st_s != "ok":
                continue
            sum_data = _parse_json_safe(sum_body)
            if not isinstance(sum_data, dict):
                continue
            if sum_data.get("type") == "disambiguation":
                continue
            desc = str(sum_data.get("description") or "")
            if _NON_COMPANY_DESC_RE.search(desc):
                continue
            page_url = (
                ((sum_data.get("content_urls") or {}).get("desktop") or {}).get("page")
                or f"https://{lang}.wikipedia.org/wiki/{quote(title.replace(' ', '_'), safe='()')}"
            )

            rev_url = (
                f"https://{lang}.wikipedia.org/w/api.php"
                f"?action=query&titles={quote(title)}&prop=revisions&rvprop=content"
                f"&rvslots=main&format=json&formatversion=2"
            )
            st_r, rev_body, _, detail_r = _http_fetch(
                rev_url,
                session=session,
                fetch_fn=fetch_fn,
                is_safe_url=is_safe_url,
                headers=headers,
                max_bytes=MAX_JSON_BYTES,
                expect_json=True,
                allowed_hosts=WIKI_ALLOWED_HOSTS,
                deadline=deadline,
                safe_cache=safe_cache,
            )
            if st_r in ("blocked", "rate_limited"):
                return _make_claim("wikipedia", st_r, source_url=rev_url, raw_text=detail_r)
            if st_r != "ok":
                continue
            rev_data = _parse_json_safe(rev_body)
            pages = ((rev_data or {}).get("query") or {}).get("pages") or [] if isinstance(rev_data, dict) else []
            if not pages or not isinstance(pages[0], dict):
                continue
            revs = pages[0].get("revisions") or []
            if not revs:
                continue
            slot = (revs[0].get("slots") or {}).get("main") or {}
            wikitext = slot.get("content") or revs[0].get("content") or ""
            claim = parse_wikipedia_infobox_headcount(
                wikitext,
                domain,
                company_name,
                source_url=page_url,
                current_year=current_year,
            )
            if claim["status"] == "ok":
                return claim
            last_status, last_url, last_detail = claim["status"], page_url, claim["raw_text"]

    return _make_claim("wikipedia", last_status, source_url=last_url, raw_text=last_detail)


def lookup_free_headcount(
    domain,
    company_name="",
    *,
    open_job_titles=(),
    countries=(),
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    deadline=None,
    env=None,
    open_role_threshold=OPEN_ROLE_FLOOR_THRESHOLD,
    open_job_count=None,
    sources=None,
    respect_country_filters=False,
    sec_tickers_cache=None,
    companies_house_api_key=None,
    sec_user_agent=None,
    current_year=None,
    state=None,
    state_lock=None,
):
    """Run free public headcount discovery without inventing midpoints.

    Returns {"claims": [...], "headcount_claims": [...], "size_bands": [...], "source_statuses": {...}}.
    """
    def _is_source_blocked(source_name):
        if state is None:
            return False
        if state_lock is not None:
            with state_lock:
                return source_name in state.get("blocked_sources", ())
        return source_name in state.get("blocked_sources", ())

    def _mark_source_blocked(source_name):
        if state is None:
            return
        if state_lock is not None:
            with state_lock:
                state.setdefault("blocked_sources", set()).add(source_name)
        else:
            state.setdefault("blocked_sources", set()).add(source_name)

    environ = os.environ if env is None else env
    selected = list(ALL_SOURCES if sources is None else [s for s in sources if s in ALL_SOURCES])
    gate_by_country = (sources is None) or respect_country_filters
    norm_countries = _normalize_countries(countries)
    host = _host_without_www(domain)

    claims = []
    source_statuses = {}
    safe_cache = {}
    owns_session = False
    active_session = session
    need_http = any(s != "open_role_floor" for s in selected)
    if need_http and fetch_fn is None and active_session is None:
        active_session = _build_safe_session()
        owns_session = True

    ch_key = (
        companies_house_api_key
        if companies_house_api_key is not None
        else str(environ.get("COMPANIES_HOUSE_API_KEY") or "").strip() or None
    )
    sec_ua = (
        sec_user_agent
        if sec_user_agent is not None
        else str(environ.get("SEC_EDGAR_USER_AGENT") or "").strip() or DEFAULT_SEC_USER_AGENT
    )

    try:
        for src in selected:
            if src == "open_role_floor":
                claim = compute_open_role_floor(
                    open_job_titles,
                    open_job_count=open_job_count,
                    threshold=open_role_threshold,
                )
            elif deadline is not None and time.monotonic() >= deadline:
                claim = _make_claim(src, "skipped", raw_text="deadline_exceeded")
            elif not host:
                claim = _make_claim(src, "skipped", raw_text="missing_domain")
            elif _is_source_blocked(src):
                claim = _make_claim(src, "skipped", raw_text="circuit_breaker_open")
            elif src == "sec_edgar":
                has_cached_tickers = isinstance(sec_tickers_cache, dict) and "data" in sec_tickers_cache
                if gate_by_country and norm_countries and "US" not in norm_countries and not has_cached_tickers:
                    claim = _make_claim(src, "skipped", raw_text="non_us_country")
                else:
                    claim = lookup_sec_edgar(
                        host,
                        company_name,
                        countries=norm_countries,
                        session=active_session,
                        fetch_fn=fetch_fn,
                        is_safe_url=is_safe_url,
                        deadline=deadline,
                        sec_tickers_cache=sec_tickers_cache,
                        user_agent=sec_ua,
                        current_year=current_year,
                        safe_cache=safe_cache,
                    )
            elif src == "companies_house":
                if gate_by_country and norm_countries and "GB" not in norm_countries and not host.endswith(".uk"):
                    claim = _make_claim(src, "skipped", raw_text="non_uk_country")
                else:
                    claim = lookup_companies_house(
                        host,
                        company_name,
                        countries=norm_countries,
                        api_key=ch_key,
                        session=active_session,
                        fetch_fn=fetch_fn,
                        is_safe_url=is_safe_url,
                        deadline=deadline,
                        safe_cache=safe_cache,
                    )
            elif src == "nordic_registry":
                nordic_hit = bool(norm_countries & {"SE", "NO"}) or host.endswith((".se", ".no"))
                if gate_by_country and not nordic_hit:
                    claim = _make_claim(src, "skipped", raw_text="non_nordic_country")
                else:
                    claim = lookup_nordic_registry(
                        host,
                        company_name,
                        countries=norm_countries,
                        session=active_session,
                        fetch_fn=fetch_fn,
                        is_safe_url=is_safe_url,
                        deadline=deadline,
                        current_year=current_year,
                        safe_cache=safe_cache,
                    )
            elif src == "wikipedia":
                claim = lookup_wikipedia(
                    host,
                    company_name,
                    countries=norm_countries,
                    session=active_session,
                    fetch_fn=fetch_fn,
                    is_safe_url=is_safe_url,
                    deadline=deadline,
                    current_year=current_year,
                    safe_cache=safe_cache,
                )
            else:
                continue

            if src != "open_role_floor" and claim["status"] in ("blocked", "rate_limited"):
                _mark_source_blocked(src)
            claims.append(claim)
            source_statuses[src] = claim["status"]
    finally:
        if owns_session and active_session is not None:
            active_session.close()

    headcount_claims = sorted({
        c["count"] for c in claims if c["status"] == "ok" and c["count"] is not None
    })
    size_bands = sorted({
        (c["min"], c["max"])
        for c in claims
        if c["status"] == "ok" and c["count"] is None and c["min"] is not None and c["max"] is not None
    })
    return {
        "claims": claims,
        "headcount_claims": headcount_claims,
        "size_bands": size_bands,
        "source_statuses": source_statuses,
    }
