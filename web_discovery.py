"""Public-web contact discovery (GitHub API, budgeted search, press-release/sitemap hints).

Zero network or DB side effects on import. All external requests are strictly
budgeted, SSRF-checked on every redirect hop, byte-capped, and respect
403/429/CAPTCHA responses by skipping gracefully without retrying or bypassing.
No emails, names, snippets, or tokens are ever logged or printed.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import socket
import time
import threading
import unicodedata
from html import unescape
from urllib.parse import parse_qs, quote, quote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from contact_matching import (
    _EMAIL_RE,
    _EXCLUDED_ROLE_RE,
    _JD_RECRUITER_RE,
    _LINKEDIN_COMPANY_RE,
    _LINKEDIN_IN_RE,
    _brand_label,
    _clean_email,
    _clean_linkedin,
    _deobfuscate_line,
    _host_without_www,
    _is_same_or_subdomain,
    _looks_like_person_name,
    _mailbox_name,
    _matches_company_email_domain,
    department_match,
    is_boilerplate_email,
    is_generic_email,
    job_department,
    role_category,
    work_email,
)

USER_AGENT = "GFIContactEnrichment/1.0 (+https://growthforimpact.co)"
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 8
MAX_REDIRECTS = 3
MAX_HTML_BYTES = 512 * 1024
MAX_JSON_BYTES = 1024 * 1024
MAX_README_BYTES = 128 * 1024
MAX_EVIDENCE_CHARS = 240
MAX_LINE_CHARS = 1200

GITHUB_API_BASE = "https://api.github.com"
DDG_HTML_URL = "https://html.duckduckgo.com/html/"
DDG_LITE_URL = "https://lite.duckduckgo.com/lite/"
BRAVE_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"

_REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")

_OSS_GENERIC_LOCALS = {
    "oss", "opensource", "dev", "devs", "developer", "developers",
    "github", "git", "code", "maintainer", "maintainers", "contrib",
    "contributors", "docs", "api", "bot", "ci", "cd", "build", "builds",
    "release", "releases", "infra", "devops", "ops", "sre", "status",
    "feedback", "hello", "help", "support", "contact", "info", "admin",
    "team", "founders", "founder", "press", "media", "pr", "security",
    "privacy", "legal", "noreply", "no-reply", "donotreply",
}

_LEGAL_SUFFIX_TOKENS = {
    "inc", "incorporated", "llc", "llp", "ltd", "limited", "corp", "corporation",
    "gmbh", "ag", "se", "sa", "sas", "sarl", "ab", "as", "oy", "oyj", "bv", "nv",
    "plc", "pvt", "pty", "co", "company", "group", "holding", "holdings",
    "technologies", "technology", "tech", "labs", "solutions", "services",
    "systems", "international", "global", "the",
}

_SOCIAL_AND_PLATFORM_HOSTS = {
    "github.com", "gitlab.com", "bitbucket.org", "linkedin.com", "twitter.com",
    "x.com", "facebook.com", "instagram.com", "youtube.com", "youtu.be",
    "medium.com", "substack.com", "notion.so", "notion.site", "linktr.ee",
    "angel.co", "wellfound.com", "crunchbase.com", "ycombinator.com",
    "wikipedia.org", "discord.gg", "discord.com", "slack.com", "t.me",
    "reddit.com", "producthunt.com", "npmjs.com", "pypi.org",
}

_TRUSTED_SEARCH_HOSTS = {
    "ycombinator.com", "wellfound.com", "angel.co", "crunchbase.com",
    "techcrunch.com", "prnewswire.com", "businesswire.com", "globenewswire.com",
    "accesswire.com", "newswire.com", "eu-startups.com", "sifted.eu",
    "linkedin.com", "github.com", "bloomberg.com", "reuters.com",
    "wikipedia.org", "forbes.com", "fastcompany.com", "venturebeat.com",
    "tracxn.com", "pitchbook.com", "f6s.com", "producthunt.com",
}

_SKIP_PRESS_HOSTS = {
    "linkedin.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
    "crunchbase.com", "wellfound.com", "angel.co", "pitchbook.com", "zoominfo.com",
    "apollo.io", "rocketreach.co", "lusha.com", "signalhire.com", "glassdoor.com",
    "indeed.com", "github.com",
}

_SKIP_EXTENSIONS = (
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
    ".css", ".js", ".zip", ".tar", ".gz", ".mp4", ".mp3", ".doc", ".docx",
    ".xls", ".xlsx", ".ppt", ".pptx",
)

_CAPTCHA_MARKERS = (
    "anomaly-modal",
    "bots use duckduckgo",
    "cc=botnet",
    "please complete the following challenge",
    "challenge-form",
    "cf-turnstile",
    "cf-challenge",
    "checking your browser",
    "g-recaptcha",
    "hcaptcha",
    "h-captcha",
    "captcha-form",
    "unusual traffic",
    "verify you are human",
    "are you a robot",
    "just a moment...",
    "ddos-guard",
    "px-captcha",
    "datadome",
)

_PR_BOILERPLATE_RE = re.compile(
    r"\b(?:media\s+contact|press\s+(?:contact|inquir(?:y|ies)|office|room)|"
    r"investor\s+relations|public\s+relations|pr\s+(?:contact|agency|inquiries)|"
    r"for\s+more\s+information,?\s+contact|journalists?\s+may\s+contact|"
    r"editorial\s+contact|general\s+inquiries)\b",
    re.I,
)

_ROLE_CLAUSE_RE = re.compile(
    r"\b(?:"
    r"co[\s\-]?founders?(?:\s*(?:&|and|/|,)\s*(?:ceo|cto|coo|cfo|cmo|president|chief\s+[a-z]+\s+officer))?|"
    r"founders?(?:\s*(?:&|and|/|,)\s*(?:ceo|cto|coo|cfo|cmo|president|chief\s+[a-z]+\s+officer))?|"
    r"founding\s+(?:partner|engineer|cto|ceo)|"
    r"chief\s+(?:executive|technology|technical|operating|financial|marketing|product|revenue|commercial|people|human\s+resources|sustainability|climate|impact|science|engineering|ai|digital|strategy|legal)(?:\s+officer)?|"
    r"(?:ceo|cto|coo|cfo|cmo|cro|cpo|vp|v\.p\.|svp|evp)(?:\s+(?:of|for)\s+[A-Za-z][A-Za-z0-9 /&,\-]{1,40}|\s+[A-Za-z][A-Za-z0-9 &\-]{1,35})?|"
    r"vice\s+president(?:\s+(?:of|for)\s+[A-Za-z][A-Za-z0-9 /&,\-]{1,45})?|"
    r"managing\s+director(?:\s+[A-Za-z][A-Za-z0-9 /&\-]{1,30})?|"
    r"(?:senior\s+|associate\s+|global\s+|regional\s+|group\s+)?head\s+(?:of\s+)?[A-Za-z][A-Za-z0-9 /&,\-]{1,45}|"
    r"(?:senior\s+|associate\s+|global\s+|regional\s+|engineering\s+|technical\s+|hiring\s+|talent\s+acquisition\s+|hr\s+|people\s+|recruitment\s+)?director(?:\s+(?:of|for)\s+[A-Za-z][A-Za-z0-9 /&,\-]{1,45})?|"
    r"(?:[A-Za-z][A-Za-z0-9/\-]{1,22}\s+){0,3}(?:hiring|engineering|talent\s+acquisition|recruitment|hr|people|department|operations|product|sales|marketing|finance|data|safety|ehs|hse|civil|electrical|mechanical)\s+manager|"
    r"talent\s+acquisition(?:\s+(?:lead|manager|partner|specialist))?|"
    r"recruiter|recruiting\s+(?:lead|manager)|staffing\s+(?:lead|manager)|sourcer|"
    r"talent\s+advisor|people\s+partner|ta\s+(?:contact|partner)|"
    r"rekryterare|rekrytering\w*|rekrytointi\w*|rekrytoija|rekruttering\w*|rekrutterer|"
    r"personalreferent(?:in)?|personalchef|personalansvarig|"
    r"hrbp|human\s+resources\s+(?:lead|manager|director|partner)|"
    r"team\s+lead(?:er)?(?:\s+[A-Za-z][A-Za-z0-9 /&\-]{1,30})?|"
    r"president|gesch[aä]ftsf[uü]hrer(?:in)?|mitgr[uü]nder(?:in)?|gr[uü]nder(?:in)?"
    r")\b",
    re.I,
)

_PERSON_NAME_PAT = (
    r"[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'\-]{1,22}"
    r"(?:\s+(?:[A-Z]\.|van|de|von|da|di|der|den|bin|al|la|[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'\-]{1,22})){1,3}"
)

_NAME_IS_ROLE_RE = re.compile(
    rf"\b(?P<name>{_PERSON_NAME_PAT})\s+(?i:is|serves?\s+as|was\s+named|has\s+been\s+named|became)\s+"
    rf"(?i:the\s+|our\s+|a\s+|an\s+|its\s+|new\s+)?(?P<role>[^.;|\n]{{3,85}})"
)
_APPOINTS_RE = re.compile(
    rf"\b(?i:appoints?|appointed|names?|named|hires?|hired|promotes?|promoted|welcomes?|welcomed)\s+"
    rf"(?P<name>{_PERSON_NAME_PAT})\s+(?i:as|to)\s+"
    rf"(?i:the\s+|our\s+|its\s+|new\s+)?(?P<role>[^.;|\n]{{3,85}})"
)
_FOUNDED_BY_RE = re.compile(
    r"\b(?i:(?:co[\s\-]?)?founded\s+by)\s+(?P<names>[^.;|\n]{5,140})"
)
_PLURAL_FOUNDERS_RE = re.compile(
    r"\b(?i:(?:co[\s\-]?)?founders?)\s*[:\-–—]\s*(?P<names>[^.;|\n]{5,180})"
)
_NAME_COMMA_ROLE_RE = re.compile(
    rf"\b(?P<name>{_PERSON_NAME_PAT})\s*(?:,|\s[-–—|]\s|\()\s*(?P<role>[^.;|\n)]{{3,85}})",
)
_ROLE_COLON_NAME_RE = re.compile(
    rf"(?P<role>(?:co[\s\-]?founder|founder|ceo|cto|coo|cfo|managing\s+director|"
    rf"head\s+of\s+[A-Za-z][A-Za-z &/\-]{{1,35}}|director\s+of\s+[A-Za-z][A-Za-z &/\-]{{1,35}}|"
    rf"vp\s+(?:of\s+)?[A-Za-z][A-Za-z &/\-]{{1,35}}|hiring\s+manager|talent\s+acquisition(?:\s+manager)?|"
    rf"recruiter|hr\s+manager)(?:\s*(?:&|and)\s*(?:ceo|cto|coo|cfo|co[\s\-]?founder|founder))?)"
    rf"\s*[:\-–—]\s*(?P<name>{_PERSON_NAME_PAT})",
    re.I,
)
_ROLE_SPACE_NAME_RE = re.compile(
    rf"\b(?P<role>(?i:co[\s\-]?founder(?:\s*(?:&|and)\s*(?:ceo|cto|coo|cfo))?|"
    rf"founder(?:\s*(?:&|and)\s*(?:ceo|cto|coo|cfo))?|"
    rf"ceo|cto|coo|cfo|managing\s+director|"
    rf"vp\s+(?:of\s+)?[A-Za-z][A-Za-z &/\-]{{2,28}}|head\s+of\s+[A-Za-z][A-Za-z &/\-]{{2,28}}|"
    rf"director\s+of\s+[A-Za-z][A-Za-z &/\-]{{2,28}}))"
    rf"\s+(?P<name>{_PERSON_NAME_PAT})\b"
)

_SITEMAP_CONTACT_HINT_RE = re.compile(
    r"/(?:newsroom|press(?:[\-_]releases?)?|media|team|our[\-_]team|people|"
    r"leadership|management|executives?|founders?|about(?:[\-_]us)?|company|"
    r"who[\-_]we[\-_]are|contact|careers?|jobs?)(?:/|$|[\-_.])",
    re.I,
)

_DOMAIN_TOKEN_RE = re.compile(r"\b(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}\b", re.I)
_EXTRA_RECRUITER_RE = re.compile(
    r"\b(?:rekrytering\w*|rekruttering\w*|rekrutterer|rekrytoija|"
    r"hr[\s\-]?chef|hr[\s\-]?specialist|hr[\s\-]?manager|personalansvarig|personalchef)\b",
    re.I,
)
_ROLE_AT_ORG_RE = re.compile(
    r"(?:\b(?:at|of|for)\s+|(?<![A-Za-z0-9._%+\-])@\s*|\|\s*)"
    r"([A-Za-z0-9][A-Za-z0-9&.\-]*(?:\s+[A-Z][A-Za-z0-9&.\-]*){0,2})",
)
_TRAILING_ROLE_STOP_RE = re.compile(
    r"\s+\b(?:at|for|in|with|from|who|and\s+formerly|formerly|previously|since|to\s+lead|"
    r"alongside|said|announced|joined|builds?|building|works?|working|leading|overseeing)\b.*$",
    re.I,
)
_TRAILING_EXEC_OF_ORG_RE = re.compile(
    r"^((?:co[\s\-]?founders?|founders?|ceo|cto|coo|cfo|cmo|cro|cpo|president|managing\s+director|"
    r"chief\s+[a-z]+\s+officer)(?:\s*(?:&|and|/)\s*(?:co[\s\-]?founders?|founders?|ceo|cto|coo|cfo|cmo|president))*)"
    r"\s+of\s+[A-Z0-9].*$",
    re.I,
)
_FOUNDER_LIST_STOP_RE = re.compile(
    r"\s+\b(?:in|to|at|from|who|with|after|during|out\s+of|based|building|is|are|was|were)\b.*$",
    re.I,
)

_EXTRA_NON_NAME_WORDS = {
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december", "monday", "tuesday",
    "wednesday", "thursday", "friday", "saturday", "sunday", "press", "release",
    "media", "news", "new", "york", "san", "francisco", "los", "angeles",
    "paris", "stockholm", "helsinki", "oslo", "copenhagen", "singapore", "tokyo",
    "founder", "founders", "cofounder", "executive", "director", "manager",
    "formerly", "previously", "appointed", "announces", "announced", "building",
    "company", "startup", "series", "seed", "round", "million", "billion",
    "combinator", "wellfound", "crunchbase", "linkedin", "github", "twitter",
    "techcrunch", "bloomberg", "reuters", "forbes", "inc", "corp", "llc", "ltd",
    "gmbh", "nuclear", "electrical", "mechanical", "civil", "software",
    "senior", "associate", "managing", "general", "principal", "staff",
}

_STOP_ORG_WORDS = {
    "the", "our", "its", "this", "that", "their", "a", "an", "new",
    "engineering", "operations", "marketing", "sales", "finance", "product",
    "data", "design", "hr", "talent", "people", "technology", "nuclear",
    "electrical", "mechanical", "civil", "energy", "climate", "safety",
    "emea", "apac", "europe", "asia", "americas", "north", "south", "global",
    "france", "germany", "sweden", "uk", "usa", "india", "company", "group",
}


def _is_public_ip(ip_obj) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            return _is_public_ip(ip_obj.ipv4_mapped)
        if ip_obj in _NAT64_WELL_KNOWN or ip_obj in _NAT64_LOCAL_USE:
            return False
    return bool(ip_obj.is_global and not ip_obj.is_multicast and not ip_obj.is_unspecified)


def _resolve_public_ips(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return []
    ips = []
    for info in infos:
        addr = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            return []
        if not _is_public_ip(ip_obj):
            return []
        ips.append(addr)
    return ips


def is_safe_public_url(url: str, resolve_dns: bool = True, cache: dict | None = None) -> bool:
    """Reject non-http(s) schemes, userinfo, non-standard ports, and non-global IPs."""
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
    ok = bool(_resolve_public_ips(host))
    if cache is not None:
        cache[host] = ok
    return ok


def _check_url_safe(url: str, is_safe_url=None, safe_hosts: dict | None = None) -> bool:
    if not is_safe_public_url(url, resolve_dns=False):
        return False
    if is_safe_url is not None:
        try:
            return bool(is_safe_url(url))
        except Exception:
            return False
    return is_safe_public_url(url, resolve_dns=True, cache=safe_hosts)


def _make_default_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    return session


def _extract_response_parts(resp, fallback_url: str, max_bytes: int, deadline: float | None):
    """Normalize a requests.Response, dict, or tuple into (status_code, headers, body, final_url)."""
    if resp is None:
        return 0, {}, "", fallback_url
    if isinstance(resp, dict):
        status = int(resp.get("status_code", 0) or 0)
        headers = dict(resp.get("headers") or {})
        body = resp.get("text")
        if body is None:
            raw = resp.get("content") or b""
            body = raw[:max_bytes].decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        return status, headers, str(body)[:max_bytes], str(resp.get("url") or fallback_url)
    if isinstance(resp, tuple):
        if len(resp) >= 4:
            status, headers, body, final_url = resp[:4]
        elif len(resp) == 3:
            status, headers, body = resp
            final_url = fallback_url
        else:
            return 0, {}, "", fallback_url
        if isinstance(body, (bytes, bytearray)):
            body = body[:max_bytes].decode("utf-8", errors="replace")
        return int(status or 0), dict(headers or {}), str(body or "")[:max_bytes], str(final_url or fallback_url)

    status = int(getattr(resp, "status_code", 0) or 0)
    headers = dict(getattr(resp, "headers", None) or {})
    final_url = str(getattr(resp, "url", None) or fallback_url)
    if status in _REDIRECT_STATUS_CODES:
        return status, headers, "", final_url
    if hasattr(resp, "iter_content"):
        try:
            chunks = []
            size = 0
            for chunk in resp.iter_content(chunk_size=16384):
                if deadline is not None and time.monotonic() >= deadline:
                    return 0, headers, "", final_url
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", errors="replace")
                chunks.append(chunk)
                size += len(chunk)
                if size >= max_bytes:
                    break
            enc = getattr(resp, "encoding", None) or "utf-8"
            body = b"".join(chunks)[:max_bytes].decode(enc, errors="replace")
            return status, headers, body, final_url
        except Exception:
            pass
    text = getattr(resp, "text", None)
    if text is None:
        raw = getattr(resp, "content", b"") or b""
        text = raw[:max_bytes].decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    return status, headers, str(text)[:max_bytes], final_url


def _detect_captcha_or_block(
    status_code: int, body: str, headers: dict | None = None, *, check_captcha_body: bool = True
) -> str | None:
    if status_code == 429:
        return "rate_limited"
    hdrs = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    if status_code == 403:
        if hdrs.get("x-ratelimit-remaining") == "0":
            return "rate_limited"
        if check_captcha_body and any(m in (body or "").lower()[:20000] for m in _CAPTCHA_MARKERS):
            return "captcha"
        return "blocked"
    if not check_captcha_body:
        return None
    ctype = hdrs.get("content-type", "")
    if ctype and "html" not in ctype and "text/plain" not in ctype:
        return None
    low = (body or "").lower()[:20000]
    if status_code in {200, 503} and any(m in low for m in _CAPTCHA_MARKERS):
        return "captcha"
    return None


def _url_origin(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return scheme, host, port


def _strip_cross_origin_headers(headers: dict) -> dict:
    return {
        k: v for k, v in headers.items()
        if str(k).lower() not in {"authorization", "x-subscription-token", "x-api-key", "cookie"}
    }


def _http_request(
    url: str,
    *,
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    safe_hosts: dict | None = None,
    headers: dict | None = None,
    params: dict | None = None,
    json_body: dict | None = None,
    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
    max_bytes: int = MAX_HTML_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    deadline: float | None = None,
    check_captcha_body: bool = True,
):
    """Fetch a public http(s) URL with SSRF checks on every hop and bounded body reads.

    Returns (status_label, status_code, headers, body, final_url).
    status_label is one of: "ok", "not_found", "rate_limited", "blocked", "captcha", "error", "timeout", "unsafe_url".
    """
    current = url
    req_params = params
    req_headers = {"User-Agent": USER_AGENT, **(headers or {})}
    owns_session = False
    if fetch_fn is None and session is None:
        session = _make_default_session()
        owns_session = True
    try:
        for hop in range(max_redirects + 1):
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.1:
                    return "timeout", 0, {}, "", current
                eff_timeout = tuple(min(t, remaining) for t in timeout) if isinstance(timeout, tuple) else min(timeout, remaining)
            else:
                eff_timeout = timeout
            if not _check_url_safe(current, is_safe_url=is_safe_url, safe_hosts=safe_hosts):
                return "unsafe_url", 0, {}, "", current
            resp = None
            try:
                if fetch_fn is not None:
                    extra = {"json": json_body} if json_body is not None else {}
                    resp = fetch_fn(current, headers=req_headers, params=req_params, timeout=eff_timeout, **extra)
                else:
                    send = session.post if json_body is not None else session.get
                    resp = send(
                        current,
                        **({"json": json_body} if json_body is not None else {}),
                        headers=req_headers,
                        params=req_params,
                        timeout=eff_timeout,
                        stream=True,
                        allow_redirects=False,
                    )
                status_code, resp_headers, body, final_url = _extract_response_parts(resp, current, max_bytes, deadline)
            except requests.Timeout:
                return "timeout", 0, {}, "", current
            except Exception:
                return "error", 0, {}, "", current
            finally:
                if resp is not None and hasattr(resp, "close"):
                    try:
                        resp.close()
                    except Exception:
                        pass

            if status_code in _REDIRECT_STATUS_CODES:
                loc = next((v for k, v in resp_headers.items() if str(k).lower() == "location"), None)
                if json_body is not None or not loc or hop >= max_redirects:
                    return "blocked", status_code, resp_headers, "", current
                next_url = urljoin(current, str(loc))
                old_origin = _url_origin(current)
                new_origin = _url_origin(next_url)
                if old_origin != new_origin or (old_origin[0] == "https" and new_origin[0] == "http"):
                    req_headers = _strip_cross_origin_headers(req_headers)
                current = next_url
                req_params = None
                continue

            block = _detect_captcha_or_block(
                status_code, body, resp_headers, check_captcha_body=check_captcha_body
            )
            if block:
                return block, status_code, resp_headers, "", final_url
            if status_code in {404, 410}:
                return "not_found", status_code, resp_headers, "", final_url
            if status_code != 200:
                return "error", status_code, resp_headers, "", final_url
            return "ok", status_code, resp_headers, body, final_url
        return "error", 0, {}, "", current
    finally:
        if owns_session:
            try:
                session.close()
            except Exception:
                pass


def _normalize_target_role(target_role: str | None) -> str:
    role = (target_role or "unknown").strip().lower()
    if role == "hiring_manager_or_ta":
        return "hiring_manager"
    if role in {"founder", "hiring_manager"}:
        return role
    return "unknown"


def _normalize_company_name(name: str) -> str:
    raw = re.sub(r"[^a-z0-9\s]+", " ", (name or "").casefold())
    tokens = [tok for tok in raw.split() if tok and tok not in _LEGAL_SUFFIX_TOKENS]
    return " ".join(tokens)


def _company_tokens(company_name: str = "", domain: str = "") -> set[str]:
    tokens = set()
    norm = _normalize_company_name(company_name)
    for tok in norm.split():
        if len(tok) >= 3:
            tokens.add(tok)
    brand = _brand_label(domain)
    if brand and len(brand) >= 3 and brand.lower() not in _LEGAL_SUFFIX_TOKENS:
        tokens.add(brand.lower())
    return tokens


def _slugify_company(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").casefold()).strip("-")
    return slug[:39]


def _clean_strict_email(raw: str, domain: str, *, allow_founders: bool = False) -> str | None:
    """Accept ONLY non-generic, non-OSS-generic, non-boilerplate, non-freemail company-domain emails."""
    norm_domain = _host_without_www(domain)
    if not norm_domain:
        return None
    email = work_email(raw, norm_domain, allow_inbox=allow_founders)
    if not email or is_boilerplate_email(email):
        return None
    local = email.partition("@")[0].lower()
    if allow_founders and local in {"founder", "founders"}:
        return email
    if is_generic_email(email):
        return None
    if local in _OSS_GENERIC_LOCALS:
        return None
    parts = [p for p in re.split(r"[._+\-]", local) if p]
    if parts and all(p in _OSS_GENERIC_LOCALS for p in parts):
        return None
    if local.startswith(("noreply", "no-reply", "donotreply")) or "users.noreply" in email:
        return None
    return email


def _extract_host_from_maybe_url(raw_url: str) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    if "://" not in u:
        u = "https://" + u
    try:
        parsed = urlparse(u)
    except ValueError:
        return ""
    return _host_without_www(parsed.hostname or "")


def _is_platform_host(host: str) -> bool:
    h = _host_without_www(host)
    return any(h == p or h.endswith("." + p) for p in _SOCIAL_AND_PLATFORM_HOSTS)


def _is_trusted_search_host(host: str) -> bool:
    h = _host_without_www(host)
    return any(h == p or h.endswith("." + p) for p in _TRUSTED_SEARCH_HOSTS)


def _is_skip_press_host(host: str) -> bool:
    h = _host_without_www(host)
    return any(h == p or h.endswith("." + p) for p in _SKIP_PRESS_HOSTS)


def _url_matches_company_domain(raw_url: str, domain: str) -> bool:
    norm_domain = _host_without_www(domain)
    host = _extract_host_from_maybe_url(raw_url)
    if not host or not norm_domain:
        return False
    return _is_same_or_subdomain(host, norm_domain) or _matches_company_email_domain(host, norm_domain)


def _text_mentions_domain(text: str, domain: str) -> bool:
    norm_domain = _host_without_www(domain)
    if not norm_domain or not text:
        return False
    low = text.lower()
    if norm_domain not in low:
        return False
    pattern = re.compile(rf"(?<![a-z0-9\-])(?:[a-z0-9\-]+\.)*{re.escape(norm_domain)}(?![a-z0-9\-])", re.I)
    return bool(pattern.search(low))


def _text_mentions_company_name(text: str, company_name: str, domain: str = "") -> bool:
    if not text:
        return False
    norm_text = re.sub(r"[^a-z0-9\s]+", " ", text.casefold())
    norm_name = _normalize_company_name(company_name)
    if norm_name:
        if re.search(rf"\b{re.escape(norm_name)}\b", norm_text):
            return True
    raw_name = re.sub(r"[^a-z0-9\s]+", " ", (company_name or "").casefold()).strip()
    if raw_name and len(raw_name) >= 4:
        if re.search(rf"\b{re.escape(raw_name)}\b", norm_text):
            return True
    brand = _brand_label(domain).lower()
    if len(brand) >= 6 and re.search(rf"\b{re.escape(brand)}\b", norm_text):
        return True
    return False


def _url_path_mentions_domain(raw_url: str, domain: str) -> bool:
    try:
        parsed = urlparse(raw_url)
    except ValueError:
        return False
    return _text_mentions_domain(f"{parsed.hostname or ''} {parsed.path or ''}", domain)


def _fold_ascii(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or "").casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _email_belongs_to_person(name: str, email: str) -> bool:
    """Reject cross-person email attachment when mailbox local-part doesn't match the person."""
    if not name or not email:
        return False
    if _mailbox_name(name, email):
        return True
    name_tokens = [re.sub(r"[^a-z0-9]", "", _fold_ascii(tok)) for tok in name.split()]
    name_tokens = [tok for tok in name_tokens if len(tok) >= 2]
    if len(name_tokens) < 2:
        return False
    first, last = name_tokens[0], name_tokens[-1]
    local = _fold_ascii(email.partition("@")[0])
    parts = [re.sub(r"[^a-z0-9]", "", p) for p in re.split(r"[._+\-]", local)]
    parts = [p for p in parts if p]
    if not parts:
        return False
    if len(parts) >= 2:
        p_first, p_last = parts[0], parts[-1]
        if p_first == first and p_last == last:
            return True
        if p_first == first[0] and p_last == last:
            return True
        if p_first == first and p_last == last[0]:
            return True
        return False
    tok = parts[0]
    return tok in {first, last, f"{first[0]}{last}", f"{first}{last[0]}"}


def _linkedin_matches_person(li_url: str | None, name: str | None) -> bool:
    """Require first and last name token overlap with a LinkedIn /in/ profile slug."""
    if not li_url or not name:
        return False
    clean = _clean_linkedin(li_url)
    if "/in/" not in clean:
        return False
    slug = clean.rstrip("/").rsplit("/", 1)[-1]
    slug_tokens = {
        re.sub(r"[^a-z0-9]", "", _fold_ascii(tok))
        for tok in re.split(r"[\-_%]+", slug)
    }
    slug_tokens = {tok for tok in slug_tokens if tok}
    name_tokens = [re.sub(r"[^a-z0-9]", "", _fold_ascii(tok)) for tok in name.split()]
    name_tokens = [tok for tok in name_tokens if len(tok) >= 2]
    if len(name_tokens) < 2:
        return False
    return name_tokens[0] in slug_tokens and name_tokens[-1] in slug_tokens


def _clean_role_title(raw_title: str, company_name: str = "", domain: str = "") -> str:
    t = re.sub(r"\s+", " ", str(raw_title or "")).strip(" .,;:|—–-\"'")
    while len(t) >= 2 and ((t[0] == "(" and t[-1] == ")") or (t[0] == "[" and t[-1] == "]")):
        t = t[1:-1].strip(" .,;:|—–-\"'")
    t = _TRAILING_ROLE_STOP_RE.sub("", t).strip(" .,;:|—–-\"'")
    t = _TRAILING_EXEC_OF_ORG_RE.sub(r"\1", t).strip(" .,;:|—–-\"'")
    t = re.sub(r"^(?:the|our|its|new|a|an)\s+", "", t, flags=re.I)
    if (company_name or domain) and re.search(r"\s[-–—]\s", t):
        left, _, tail = t.rpartition(" - ")
        if not left:
            for sep in (" – ", " — "):
                if sep in t:
                    left, _, tail = t.rpartition(sep)
                    break
        if left and tail and (
            _text_mentions_company_name(tail, company_name, domain)
            or _text_mentions_domain(tail, domain)
        ):
            t = left.strip(" .,;:|—–-")
    return t[:100]


def _clean_candidate_name(raw_name: str, brand_tokens: set[str] | frozenset[str] = ()) -> str | None:
    name = re.sub(r"\s+", " ", str(raw_name or "")).strip(" .,;:|—–-()[]\"'")
    if not name:
        return None
    parts = name.split()
    while parts and (parts[0].lower() in _EXTRA_NON_NAME_WORDS or role_category(parts[0]) != "other"):
        parts.pop(0)
    while parts and parts[-1].lower() in _EXTRA_NON_NAME_WORDS:
        parts.pop()
    name = " ".join(parts)
    if not _looks_like_person_name(name, brand_tokens):
        return None
    if any(tok.lower().rstrip(".") in _EXTRA_NON_NAME_WORDS for tok in name.split()):
        return None
    return name


def _normalize_department_hint(title: str, departments=()) -> str | None:
    if not title:
        return None
    dept = job_department({"title": title})
    if dept:
        return dept
    for wanted in departments or ():
        if wanted and department_match(title, [wanted]):
            return str(wanted)
    return None


def _canonical_role_kind(title: str) -> str:
    cat = role_category(title)
    if cat in {"recruiter", "hr"}:
        return cat
    if _JD_RECRUITER_RE.search(title or "") or _EXTRA_RECRUITER_RE.search(title or ""):
        return "recruiter"
    return "dept_lead" if cat == "dept_head" else cat


def _is_recruiter_or_hr(title: str) -> bool:
    return _canonical_role_kind(title) in {"recruiter", "hr"}


def _make_person(
    *,
    name: str | None,
    title: str,
    email: str | None,
    linkedin_url: str | None,
    provider: str,
    source_url: str | None,
    evidence: str | None,
    domain: str,
    company_name: str = "",
    departments=(),
) -> dict:
    clean_email = _clean_strict_email(email, domain) if email else None
    clean_li = _clean_linkedin(linkedin_url) if linkedin_url else ""
    if "/in/" not in clean_li:
        clean_li = ""
    clean_title = _clean_role_title(title, company_name=company_name, domain=domain) or "Leadership contact"
    kind = _canonical_role_kind(clean_title)
    return {
        "name": name or None,
        "title": clean_title,
        "email": clean_email,
        "email_status": "unverified" if clean_email else "unknown",
        "linkedin_url": clean_li or None,
        "provider": provider,
        "source_url": source_url or None,
        "evidence": re.sub(r"\s+", " ", str(evidence or "")).strip()[:MAX_EVIDENCE_CHARS] or None,
        "department": _normalize_department_hint(clean_title, departments),
        "role_kind": kind,
    }


def _foreign_org_in_clause(clause: str, company_name: str, domain: str, org_login: str = "") -> bool:
    """Reject 'CTO of OtherCorp', 'CTO @OtherCorp', or 'VP | OtherCorp' when org != target."""
    tokens = _company_tokens(company_name, domain)
    if org_login:
        tokens.add(_slugify_company(org_login))
    norm_name = _normalize_company_name(company_name)
    norm_login = _slugify_company(org_login)
    for match in _ROLE_AT_ORG_RE.finditer(clause or ""):
        token_raw = match.group(0).lstrip()
        org = match.group(1).strip(" .,;:|—–-()")
        is_at_sign = token_raw.startswith("@")
        is_pipe = token_raw.startswith("|")
        is_of = token_raw.lower().startswith("of ")
        if not is_at_sign and org and not org[0].isupper():
            continue
        org_words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", org)]
        if not org_words:
            continue
        if all(w in _STOP_ORG_WORDS or w in _EXTRA_NON_NAME_WORDS for w in org_words):
            continue
        if is_pipe and any(w in _STOP_ORG_WORDS or w in _EXTRA_NON_NAME_WORDS for w in org_words[:1]):
            continue
        if _text_mentions_domain(org, domain):
            continue
        norm_org = _normalize_company_name(org)
        if not norm_org:
            continue
        if norm_login and _slugify_company(org) == norm_login:
            continue
        if norm_name and (norm_org == norm_name or norm_name in norm_org or norm_org in norm_name):
            continue
        if any(w in tokens for w in norm_org.split() if len(w) >= 3):
            continue
        prefix = clause[:match.start()].lower()
        if is_of:
            if not re.search(
                r"\b(?:founder|co[\s\-]?founder|ceo|cto|coo|cfo|cmo|president|managing\s+director)\s*$",
                prefix.rstrip(),
            ):
                continue
        elif not re.search(
            r"\b(?:founder|co[\s\-]?founder|ceo|cto|coo|cfo|vp|vice\s+president|director|head|manager|president)\b[^.;]{0,35}$",
            prefix,
        ):
            continue
        return True
    return False


def _is_actionable_or_recruiter_role(title: str) -> tuple[bool, bool]:
    """Return (keep_as_target, is_excluded_recruiter)."""
    cat = _canonical_role_kind(title)
    if cat in {"recruiter", "hr"}:
        return False, True
    if _EXCLUDED_ROLE_RE.search(title or ""):
        return False, False
    if cat in {"founder", "hiring_manager", "dept_lead", "exec"}:
        return True, False
    return False, False


def _extract_people_from_text_block(
    text: str,
    *,
    company_name: str,
    domain: str,
    provider: str,
    source_url: str,
    departments=(),
    page_linkedin_url: str | None = None,
    allow_email_only_named: bool = True,
    skip_pr_boilerplate: bool = True,
    allow_founders: bool = False,
) -> tuple[list[dict], list[dict], list[str]]:
    """Extract (people, excluded_people, emails) from a snippet, README, or press release."""
    people: list[dict] = []
    excluded: list[dict] = []
    emails: list[str] = []
    brand_tokens = _company_tokens(company_name, domain)
    if not text:
        return people, excluded, emails

    # Normalize line-by-line while keeping segments isolated so person A never inherits person B's email.
    raw_lines = re.split(r"[\r\n]+", str(text))
    segments: list[str] = []
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        deob = _deobfuscate_line(line[:MAX_LINE_CHARS])
        for part in re.split(r"\s*[|•;]\s*|(?<=[.!?])\s+(?=[A-ZÀ-ÖØ-Þ])", deob):
            part = re.sub(r"\s+", " ", part).strip()
            if part:
                segments.append(part[:MAX_LINE_CHARS])

    seen_keys: set[tuple] = set()

    def _add_record(name, title, email, seg, linkedin_url=None, force_excluded=False):
        clean_e = _clean_strict_email(email, domain, allow_founders=allow_founders) if email else None
        is_target, is_rec = _is_actionable_or_recruiter_role(title)
        if force_excluded or is_rec:
            rec = _make_person(
                name=name, title=title or "Recruiter", email=clean_e, linkedin_url=None,
                provider=provider, source_url=source_url, evidence=seg, domain=domain,
                company_name=company_name, departments=departments,
            )
            key = ("ex", (rec["name"] or "").casefold(), rec["email"] or "", rec["title"].casefold())
            if key not in seen_keys:
                seen_keys.add(key)
                excluded.append(rec)
            return
        if clean_e:
            emails.append(clean_e)
        if not is_target:
            if allow_email_only_named and clean_e and name:
                rec = _make_person(
                    name=name, title=title or "Company contact (web)", email=clean_e,
                    linkedin_url=linkedin_url, provider=provider, source_url=source_url,
                    evidence=seg, domain=domain, company_name=company_name, departments=departments,
                )
                key = ("ok", (rec["name"] or "").casefold(), rec["email"] or "", rec["title"].casefold())
                if key not in seen_keys:
                    seen_keys.add(key)
                    people.append(rec)
            return
        if not (name or clean_e):
            return
        rec = _make_person(
            name=name, title=title, email=clean_e, linkedin_url=linkedin_url,
            provider=provider, source_url=source_url, evidence=seg, domain=domain,
            company_name=company_name, departments=departments,
        )
        key = ("ok", (rec["name"] or "").casefold(), rec["email"] or "", rec["title"].casefold())
        if key not in seen_keys:
            seen_keys.add(key)
            people.append(rec)

    for seg in segments:
        if skip_pr_boilerplate and _PR_BOILERPLATE_RE.search(seg):
            # Still record any recruiter emails? PR/press agency contacts are skipped entirely.
            continue

        seg_emails = []
        for em in _EMAIL_RE.finditer(seg):
            cleaned = _clean_strict_email(em.group(0), domain, allow_founders=allow_founders)
            if cleaned and cleaned not in seg_emails:
                seg_emails.append(cleaned)

        extracted_in_seg: list[tuple[str | None, str, int, int]] = []

        # 1. Plural founder lists: "Founded by Maya West and Alex Park" / "Founders: Maya West (CEO), Alex Park (CTO)"
        for pm in (*_FOUNDED_BY_RE.finditer(seg), *_PLURAL_FOUNDERS_RE.finditer(seg)):
            list_text = _FOUNDER_LIST_STOP_RE.sub("", pm.group("names"))
            items = re.split(r"\s*,\s*|\s+\band\b\s+|\s*&\s*", list_text)
            for item in items[:6]:
                item = item.strip()
                if not item:
                    continue
                role_in_paren = re.search(r"\(([^)]{2,40})\)", item)
                base = re.sub(r"\([^)]*\)", "", item).strip()
                cand_name = _clean_candidate_name(base, brand_tokens)
                if not cand_name:
                    continue
                role_str = "Co-Founder"
                if role_in_paren and _ROLE_CLAUSE_RE.search(role_in_paren.group(1)):
                    inner = _clean_role_title(role_in_paren.group(1))
                    if "founder" not in inner.lower():
                        role_str = f"Co-Founder & {inner}"
                    else:
                        role_str = inner
                if not _EXCLUDED_ROLE_RE.search(seg[max(0, pm.start() - 20):pm.end()]):
                    extracted_in_seg.append((cand_name, role_str, pm.start(), pm.end()))

        # 2. Structured "<Name> is <Role>", "appoints <Name> as <Role>"
        for pat in (_NAME_IS_ROLE_RE, _APPOINTS_RE):
            for m in pat.finditer(seg):
                cand_name = _clean_candidate_name(m.group("name"), brand_tokens)
                role_match = _ROLE_CLAUSE_RE.search(m.group("role"))
                if not cand_name or not role_match:
                    continue
                role_text = _clean_role_title(role_match.group(0))
                clause = seg[m.start():min(len(seg), m.end() + 40)]
                if _EXCLUDED_ROLE_RE.search(clause) or _foreign_org_in_clause(clause, company_name, domain):
                    continue
                extracted_in_seg.append((cand_name, role_text, m.start(), m.end()))

        # 3. "<Role>: <Name>"
        for m in _ROLE_COLON_NAME_RE.finditer(seg):
            cand_name = _clean_candidate_name(m.group("name"), brand_tokens)
            role_text = _clean_role_title(m.group("role"))
            if not cand_name or not role_text:
                continue
            clause = seg[max(0, m.start() - 15):min(len(seg), m.end() + 30)]
            if _EXCLUDED_ROLE_RE.search(clause) or _foreign_org_in_clause(clause, company_name, domain):
                continue
            extracted_in_seg.append((cand_name, role_text, m.start(), m.end()))

        # 4. "<Name>, <Role>" / "<Name> - <Role>" / "<Name> (<Role>)"
        for m in _NAME_COMMA_ROLE_RE.finditer(seg):
            cand_name = _clean_candidate_name(m.group("name"), brand_tokens)
            role_text_raw = m.group("role")
            role_match = _ROLE_CLAUSE_RE.match(role_text_raw.strip())
            if not cand_name or not role_match:
                continue
            role_text = _clean_role_title(role_match.group(0))
            clause = seg[max(0, m.start() - 15):min(len(seg), m.end() + 30)]
            if _EXCLUDED_ROLE_RE.search(clause) or _foreign_org_in_clause(clause, company_name, domain):
                continue
            extracted_in_seg.append((cand_name, role_text, m.start(), m.end()))

        # 5. "<Role> <Name>" (fallback when no punctuation separator)
        if not extracted_in_seg:
            for m in _ROLE_SPACE_NAME_RE.finditer(seg):
                cand_name = _clean_candidate_name(m.group("name"), brand_tokens)
                role_text = _clean_role_title(m.group("role"))
                if not cand_name or not role_text:
                    continue
                clause = seg[max(0, m.start() - 15):min(len(seg), m.end() + 30)]
                if _EXCLUDED_ROLE_RE.search(clause) or _foreign_org_in_clause(clause, company_name, domain):
                    continue
                extracted_in_seg.append((cand_name, role_text, m.start(), m.end()))

        # Deduplicate extracted people within this segment while keeping order.
        dedup_seg: list[tuple[str | None, str, int, int]] = []
        seen_names_in_seg: set[str] = set()
        for nm, rl, st, en in extracted_in_seg:
            if nm:
                low_nm = nm.casefold()
                if low_nm in seen_names_in_seg:
                    continue
                seen_names_in_seg.add(low_nm)
            dedup_seg.append((nm, rl, st, en))

        # Strict email & LinkedIn attachment: require name/mailbox and name/slug overlap (no cross-person leak).
        used_emails: set[str] = set()
        for nm, rl, _st, _en in dedup_seg:
            attached_email = None
            if seg_emails and nm:
                for em in seg_emails:
                    if em in used_emails:
                        continue
                    if _mailbox_name(nm, em):
                        attached_email = em
                        used_emails.add(em)
                        break
                if not attached_email and len(dedup_seg) == 1 and len(seg_emails) == 1:
                    only_em = seg_emails[0]
                    if only_em not in used_emails and _email_belongs_to_person(nm, only_em):
                        attached_email = only_em
                        used_emails.add(only_em)
            li_url = page_linkedin_url if _linkedin_matches_person(page_linkedin_url, nm) else None
            _add_record(nm, rl, attached_email, seg, linkedin_url=li_url)

        # Standalone valid company-domain emails in this segment tied to a single non-extracted named person.
        seg_role_m = _ROLE_CLAUSE_RE.search(seg)
        seg_is_rec = bool(not dedup_seg and seg_role_m and _is_recruiter_or_hr(seg_role_m.group(0)))
        for em in seg_emails:
            if em in used_emails:
                continue
            if seg_is_rec:
                _add_record(_mailbox_name(seg, em), _clean_role_title(seg_role_m.group(0)), em, seg, force_excluded=True)
                continue
            emails.append(em)
            if allow_email_only_named:
                matched_name = _mailbox_name(seg, em)
                if matched_name and _clean_candidate_name(matched_name, brand_tokens):
                    title = _clean_role_title(seg_role_m.group(0)) if seg_role_m else "Company contact (web)"
                    if _EXCLUDED_ROLE_RE.search(seg):
                        continue
                    _add_record(matched_name, title, em, seg)

    return people, excluded, sorted(set(emails))


def _merge_person_fields(existing: dict, p: dict) -> None:
    if not existing.get("name") and p.get("name"):
        existing["name"] = p["name"]
    if (not existing.get("email")) and p.get("email"):
        existing["email"] = p["email"]
        existing["email_status"] = "unverified"
    if not existing.get("linkedin_url") and p.get("linkedin_url"):
        existing["linkedin_url"] = p["linkedin_url"]
    if existing.get("role_kind") == "other" and p.get("role_kind") in {"founder", "hiring_manager", "dept_lead", "dept_head", "exec"}:
        existing["title"] = p["title"]
        existing["role_kind"] = p["role_kind"]
        existing["department"] = p.get("department") or existing.get("department")
    if not existing.get("department") and p.get("department"):
        existing["department"] = p["department"]
    if not existing.get("source_url") and p.get("source_url"):
        existing["source_url"] = p["source_url"]
    if not existing.get("evidence") and p.get("evidence"):
        existing["evidence"] = p["evidence"]


def _dedupe_people(people: list[dict]) -> list[dict]:
    """Merge duplicate people preserving highest-signal non-empty fields without cross-person leakage."""
    out: dict[tuple, dict] = {}
    for p in people:
        email = p.get("email")
        name_key = (p.get("name") or "").casefold()
        li = p.get("linkedin_url") or ""
        src = p.get("source_url") or ""
        if email:
            key = ("email", email)
        elif li:
            key = ("li", li)
        elif name_key:
            key = ("name", name_key, (p.get("role_kind") or ""))
        else:
            key = ("raw", src, p.get("title") or "")
        existing = out.get(key)
        if existing is None:
            out[key] = dict(p)
            continue
        _merge_person_fields(existing, p)

    # Secondary safe merge: same source_url AND exact same name where one record holds
    # the person's role title (email=None) and another holds their verified-pattern email.
    records = list(out.values())
    merged: list[dict] = []
    for rec in records:
        nm = (rec.get("name") or "").casefold()
        src = rec.get("source_url") or ""
        hit = None
        if nm and src:
            for prev in merged:
                if (prev.get("name") or "").casefold() != nm or (prev.get("source_url") or "") != src:
                    continue
                e1, e2 = prev.get("email"), rec.get("email")
                if e1 and e2 and e1 != e2:
                    continue
                r1, r2 = prev.get("role_kind"), rec.get("role_kind")
                if r1 == r2 or r1 == "other" or r2 == "other":
                    hit = prev
                    break
        if hit is not None:
            _merge_person_fields(hit, rec)
        else:
            merged.append(rec)
    return merged


def _rank_people(people: list[dict], target_role: str, departments=()) -> list[dict]:
    role = _normalize_target_role(target_role)

    def _score(p: dict):
        cat = p.get("role_kind") or _canonical_role_kind(p.get("title") or "")
        role_hit = (
            (role == "founder" and cat == "founder")
            or (role == "hiring_manager" and (cat == "hiring_manager" or department_match(p.get("title"), departments)))
            or (role == "unknown" and cat in {"founder", "hiring_manager", "dept_lead", "dept_head", "exec"})
        )
        return (
            role_hit,
            bool(p.get("email")),
            cat in {"founder", "hiring_manager"},
            cat in {"dept_lead", "dept_head"},
            cat == "exec",
            bool(p.get("linkedin_url")),
            bool(p.get("name")),
        )

    return sorted(people, key=_score, reverse=True)


# ---------------------------------------------------------------------------
# 1. GitHub Public API Discovery
# ---------------------------------------------------------------------------

def verify_github_org(org: dict, company_name: str, domain: str) -> tuple[bool, str]:
    """Strictly verify a GitHub org matches the company website domain (reject homonyms)."""
    if not isinstance(org, dict) or not org.get("login"):
        return False, "invalid_org"
    norm_domain = _host_without_www(domain)
    if not norm_domain:
        return False, "missing_domain"

    blog = str(org.get("blog") or "").strip()
    blog_host = _extract_host_from_maybe_url(blog)
    org_email = _clean_email(org.get("email") or "")
    email_dom = org_email.partition("@")[2] if org_email else ""
    is_verified = bool(org.get("is_verified"))

    blog_matches = bool(blog_host and not _is_platform_host(blog_host) and _url_matches_company_domain(blog, norm_domain))
    email_matches = bool(email_dom and _matches_company_email_domain(email_dom, norm_domain))

    # Reject if org explicitly links a different real website (homonym org!).
    if blog_host and not _is_platform_host(blog_host) and not blog_matches:
        return False, "blog_domain_mismatch"

    org_label = " ".join(x for x in (str(org.get("name") or ""), str(org.get("login") or "")) if x)
    name_matches = _text_mentions_company_name(org_label, company_name, norm_domain) or (
        _slugify_company(org.get("login") or "") in {
            _slugify_company(company_name),
            _slugify_company(_brand_label(norm_domain)),
        }
        and bool(_slugify_company(org.get("login") or ""))
    )

    if is_verified and (blog_matches or email_matches):
        return True, "verified_org_domain_match"
    if blog_matches:
        return True, "blog_domain_match"
    if email_matches and name_matches:
        return True, "email_domain_and_name_match"
    return False, "unverified_homonym_risk"


def _github_headers(token: str | None, accept: str = "application/vnd.github+json") -> dict:
    headers = {
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _member_matches_company(
    user: dict, org_login: str, company_name: str, domain: str, *, require_explicit_match: bool = False
) -> bool:
    norm_domain = _host_without_www(domain)
    email = _clean_strict_email(user.get("email") or "", norm_domain)
    if email:
        return True
    blog = str(user.get("blog") or "").strip()
    if blog and not _is_platform_host(_extract_host_from_maybe_url(blog)) and _url_matches_company_domain(blog, norm_domain):
        return True
    company_field = str(user.get("company") or "").strip().lstrip("@")
    if not company_field:
        return not require_explicit_match
    if company_field.casefold() == org_login.casefold():
        return True
    if _text_mentions_domain(company_field, norm_domain) or _text_mentions_company_name(company_field, company_name, norm_domain):
        return True
    return False


def _decode_github_readme(body: str, content_type: str = "") -> str:
    if not body:
        return ""
    if "json" in (content_type or "").lower() or body.lstrip().startswith("{"):
        try:
            payload = json.loads(body)
        except ValueError:
            return body[:MAX_README_BYTES]
        if isinstance(payload, dict) and payload.get("content") and payload.get("encoding") == "base64":
            try:
                decoded = base64.b64decode(payload["content"], validate=False)
                return decoded[:MAX_README_BYTES].decode("utf-8", errors="replace")
            except Exception:
                return ""
    return body[:MAX_README_BYTES]


def _state_is_blocked(state, provider, lock=None):
    if state is None:
        return False
    if lock is not None:
        with lock:
            return provider in state.get("blocked_providers", ())
    return provider in state.get("blocked_providers", ())


def _state_mark_blocked(state, provider, lock=None):
    if state is None:
        return
    if lock is not None:
        with lock:
            state.setdefault("blocked_providers", set()).add(provider)
    else:
        state.setdefault("blocked_providers", set()).add(provider)


def _state_bump_failure(state, key, lock=None, threshold=2):
    if state is None:
        return False
    if lock is not None:
        with lock:
            counts = state.setdefault("timeouts", {})
            counts[key] = counts.get(key, 0) + 1
            if counts[key] >= threshold:
                state.setdefault("blocked_providers", set()).add(key)
                return True
            return False
    counts = state.setdefault("timeouts", {})
    counts[key] = counts.get(key, 0) + 1
    if counts[key] >= threshold:
        state.setdefault("blocked_providers", set()).add(key)
        return True
    return False


def _state_reset_failure(state, key, lock=None):
    if state is None:
        return
    if lock is not None:
        with lock:
            if "timeouts" in state:
                state["timeouts"][key] = 0
    elif "timeouts" in state:
        state["timeouts"][key] = 0


def discover_github(
    domain: str,
    company_name: str = "",
    *,
    departments=(),
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    safe_hosts: dict | None = None,
    github_token: str | None = None,
    env=None,
    max_requests: int = 6,
    deadline: float | None = None,
    cache: dict | None = None,
    state: dict | None = None,
    state_lock=None,
) -> dict:
    """Discover founders/maintainers and published company-domain emails via public GitHub API."""
    norm_domain = _host_without_www(domain)
    result = {
        "people": [],
        "excluded_people": [],
        "emails": [],
        "email_sources": {},
        "github_org": None,
        "source_urls": [],
        "requests_made": 0,
        "status": "skipped",
    }
    if not norm_domain or max_requests <= 0:
        return result

    if _state_is_blocked(state, "github", state_lock):
        result["status"] = "rate_limited"
        return result
    search_blocked = _state_is_blocked(state, "github_search", state_lock)

    env_map = os.environ if env is None else env
    token = github_token if github_token is not None else (env_map.get("GITHUB_TOKEN") or "").strip() or None
    req_cache = cache if cache is not None else {}
    requests_made = 0
    last_block_status = None

    def _gh_get(url: str, *, accept: str = "application/vnd.github+json", max_bytes: int = MAX_JSON_BYTES):
        nonlocal requests_made, last_block_status
        cache_key = ("gh", accept, url)
        if cache_key in req_cache:
            return req_cache[cache_key]
        if requests_made >= max_requests or _state_is_blocked(state, "github", state_lock):
            return "budget", 0, {}, "", url
        requests_made += 1
        status, code, hdrs, body, final_url = _http_request(
            url,
            session=session,
            fetch_fn=fetch_fn,
            is_safe_url=is_safe_url,
            safe_hosts=safe_hosts,
            headers=_github_headers(token, accept=accept),
            max_bytes=max_bytes,
            deadline=deadline,
            check_captcha_body=False,
        )
        hdrs_low = {str(k).lower(): str(v) for k, v in (hdrs or {}).items()}
        gh_key = "github_search" if "/search/" in url else "github"
        if status in {"rate_limited", "captcha"} or hdrs_low.get("x-ratelimit-remaining") == "0":
            _state_mark_blocked(state, gh_key, state_lock)
            last_block_status = "rate_limited" if status != "captcha" else "captcha"
        elif status == "blocked":
            _state_bump_failure(state, gh_key, state_lock, threshold=2)
            last_block_status = "blocked"
        elif status in {"ok", "not_found"}:
            _state_reset_failure(state, gh_key, state_lock)
        out = (status, code, hdrs_low, body, final_url)
        if status in {"ok", "not_found"}:
            req_cache[cache_key] = out
        return out

    # Step 1: Direct org slug probes first (brand label, then normalized company name).
    candidate_slugs = []
    for raw_slug in (_brand_label(norm_domain), _normalize_company_name(company_name)):
        slug = _slugify_company(raw_slug)
        if slug and len(slug) >= 2 and slug not in candidate_slugs:
            candidate_slugs.append(slug)

    verified_org = None
    match_reason = ""
    for probe_slug in candidate_slugs[:2]:
        if requests_made >= max_requests or _state_is_blocked(state, "github", state_lock):
            break
        slug_url = f"{GITHUB_API_BASE}/orgs/{quote(probe_slug, safe='')}"
        st, _code, _hdrs, body, _final = _gh_get(slug_url)
        if st == "ok" and body:
            try:
                org_data = json.loads(body)
            except ValueError:
                org_data = None
            if isinstance(org_data, dict):
                ok, reason = verify_github_org(org_data, company_name, norm_domain)
                if ok:
                    verified_org = org_data
                    match_reason = reason
                    break

    # Step 2: Org search if direct slugs missed or didn't verify (separate rate-limit bucket).
    if (
        verified_org is None
        and not search_blocked
        and not _state_is_blocked(state, "github_search", state_lock)
        and requests_made < max_requests
        and not _state_is_blocked(state, "github", state_lock)
    ):
        query_term = _normalize_company_name(company_name) or _brand_label(norm_domain)
        if query_term:
            search_url = f"{GITHUB_API_BASE}/search/users?q={quote_plus(f'{query_term} type:org')}&per_page=5"
            st, _code, _hdrs, body, _final = _gh_get(search_url)
            if st == "ok" and body:
                try:
                    items = (json.loads(body) or {}).get("items") or []
                except ValueError:
                    items = []
                checked = 0
                for item in items:
                    if checked >= 2 or requests_made >= max_requests or _state_is_blocked(state, "github", state_lock):
                        break
                    login = str((item or {}).get("login") or "").strip()
                    if not login or _slugify_company(login) in candidate_slugs[:2]:
                        continue
                    checked += 1
                    st2, _c2, _h2, body2, _f2 = _gh_get(f"{GITHUB_API_BASE}/orgs/{quote(login, safe='')}")
                    if st2 != "ok" or not body2:
                        continue
                    try:
                        org_data = json.loads(body2)
                    except ValueError:
                        continue
                    ok, reason = verify_github_org(org_data, company_name, norm_domain)
                    if ok:
                        verified_org = org_data
                        match_reason = reason
                        break

    if verified_org is None:
        result["requests_made"] = requests_made
        result["status"] = last_block_status or "not_found"
        return result

    login = verified_org["login"]
    org_html_url = verified_org.get("html_url") or f"https://github.com/{login}"
    result["github_org"] = {
        "login": login,
        "html_url": org_html_url,
        "name": verified_org.get("name"),
        "blog": verified_org.get("blog"),
        "verified": bool(verified_org.get("is_verified")),
        "match_reason": match_reason,
    }
    result["source_urls"].append(org_html_url)

    people: list[dict] = []
    excluded: list[dict] = []
    emails: set[str] = set()
    email_sources: dict[str, str] = {}

    def _record_email(em: str | None, src_url: str):
        if em:
            emails.add(em)
            email_sources.setdefault(em, src_url)

    # Org metadata email + description.
    org_email = _clean_strict_email(verified_org.get("email") or "", norm_domain)
    if org_email:
        _record_email(org_email, org_html_url)
        people.append(_make_person(
            name=None,
            title="GitHub org contact",
            email=org_email,
            linkedin_url=None,
            provider="github_public",
            source_url=org_html_url,
            evidence=f"Public email on verified GitHub org {login}",
            domain=norm_domain,
            departments=departments,
        ))
    org_desc = str(verified_org.get("description") or "").strip()
    if org_desc:
        p_desc, ex_desc, em_desc = _extract_people_from_text_block(
            org_desc, company_name=company_name, domain=norm_domain,
            provider="github_public", source_url=org_html_url, departments=departments,
        )
        people.extend(p_desc)
        excluded.extend(ex_desc)
        for em in em_desc:
            _record_email(em, org_html_url)

    # Step 3: Public members & non-fork repos.
    member_logins: list[str] = []
    if requests_made < max_requests and not _state_is_blocked(state, "github", state_lock):
        st, _c, _h, body, _f = _gh_get(f"{GITHUB_API_BASE}/orgs/{quote(login, safe='')}/public_members?per_page=10")
        if st == "ok" and body:
            try:
                members = json.loads(body) or []
            except ValueError:
                members = []
            for m in members:
                if isinstance(m, dict) and m.get("type", "User") == "User":
                    ml = str(m.get("login") or "").strip()
                    if ml and not ml.lower().endswith("[bot]"):
                        member_logins.append(ml)

    top_repos: list[dict] = []
    if requests_made < max_requests and not _state_is_blocked(state, "github", state_lock):
        st, _c, _h, body, _f = _gh_get(f"{GITHUB_API_BASE}/orgs/{quote(login, safe='')}/repos?type=sources&sort=pushed&per_page=10")
        if st == "ok" and body:
            try:
                repos = json.loads(body) or []
            except ValueError:
                repos = []
            sources_only = [
                r for r in repos
                if isinstance(r, dict) and not r.get("fork") and not r.get("archived") and r.get("name")
            ]
            top_repos = sorted(
                sources_only,
                key=lambda r: (int(r.get("stargazers_count") or 0), str(r.get("pushed_at") or "")),
                reverse=True,
            )

    def _inspect_readme(repo: dict):
        repo_name = str(repo["name"])
        repo_url = repo.get("html_url") or f"https://github.com/{login}/{repo_name}"
        st, _c, hdrs, body, _f = _gh_get(
            f"{GITHUB_API_BASE}/repos/{quote(login, safe='')}/{quote(repo_name, safe='')}/readme",
            accept="application/vnd.github.raw+json",
            max_bytes=MAX_README_BYTES,
        )
        if st != "ok" or not body:
            return
        readme_text = _decode_github_readme(body, hdrs.get("content-type", ""))
        if not readme_text:
            return
        p_rm, ex_rm, em_rm = _extract_people_from_text_block(
            readme_text, company_name=company_name, domain=norm_domain,
            provider="github_public", source_url=repo_url, departments=departments,
        )
        if p_rm or ex_rm or em_rm:
            result["source_urls"].append(repo_url)
        people.extend(p_rm)
        excluded.extend(ex_rm)
        for em in em_rm:
            _record_email(em, repo_url)

    def _inspect_user(user_login: str, *, is_contributor: bool = False):
        st, _c, _h, body, _f = _gh_get(f"{GITHUB_API_BASE}/users/{quote(user_login, safe='')}")
        if st != "ok" or not body:
            return
        try:
            user = json.loads(body)
        except ValueError:
            return
        if not isinstance(user, dict) or user.get("type", "User") != "User":
            return
        if not _member_matches_company(
            user, login, company_name, norm_domain, require_explicit_match=is_contributor
        ):
            return
        user_url = user.get("html_url") or f"https://github.com/{user_login}"
        user_name = str(user.get("name") or "").strip() or None
        if user_name and not _looks_like_person_name(user_name, _company_tokens(company_name, norm_domain)):
            user_name = None
        user_email = _clean_strict_email(user.get("email") or "", norm_domain)
        bio = str(user.get("bio") or "").strip()
        if bio:
            # Check bio for explicit role titles (e.g. "CTO @Northgrid", "Co-founder & CEO").
            bio_deob = _deobfuscate_line(bio[:MAX_LINE_CHARS])
            if not user_email:
                for em in _EMAIL_RE.finditer(bio_deob):
                    cleaned = _clean_strict_email(em.group(0), norm_domain)
                    if cleaned:
                        user_email = cleaned
                        break
            role_match = _ROLE_CLAUSE_RE.search(bio_deob)
            if role_match:
                title = _clean_role_title(role_match.group(0))
                if not _EXCLUDED_ROLE_RE.search(bio_deob) and not _foreign_org_in_clause(
                    bio_deob, company_name, norm_domain, org_login=login
                ):
                    is_target, is_rec = _is_actionable_or_recruiter_role(title)
                    rec = _make_person(
                        name=user_name, title=title, email=user_email, linkedin_url=None,
                        provider="github_public", source_url=user_url, evidence=bio_deob,
                        domain=norm_domain, departments=departments,
                    )
                    if is_rec:
                        excluded.append(rec)
                        return
                    if is_target:
                        people.append(rec)
                        result["source_urls"].append(user_url)
                        _record_email(user_email, user_url)
                        return
        if user_email and user_name:
            people.append(_make_person(
                name=user_name, title="GitHub maintainer", email=user_email, linkedin_url=None,
                provider="github_public", source_url=user_url,
                evidence=bio or f"Verified org {login} member profile",
                domain=norm_domain, departments=departments,
            ))
            result["source_urls"].append(user_url)
            _record_email(user_email, user_url)

    # Spend remaining budget: top README first, then member profiles, then extra READMEs.
    readmes_checked = 0
    if top_repos and requests_made < max_requests and not _state_is_blocked(state, "github", state_lock):
        _inspect_readme(top_repos[0])
        readmes_checked = 1

    # Fallback to top repo contributors only when public_members is empty and budget permits.
    from_contributors = False
    if not member_logins and top_repos and requests_made + 1 < max_requests and not _state_is_blocked(state, "github", state_lock):
        top_name = str(top_repos[0]["name"])
        st, _c, _h, body, _f = _gh_get(
            f"{GITHUB_API_BASE}/repos/{quote(login, safe='')}/{quote(top_name, safe='')}/contributors?per_page=5"
        )
        if st == "ok" and body:
            try:
                contribs = json.loads(body) or []
            except ValueError:
                contribs = []
            for c in contribs:
                if isinstance(c, dict) and c.get("type", "User") == "User":
                    cl = str(c.get("login") or "").strip()
                    if cl and not cl.lower().endswith("[bot]"):
                        member_logins.append(cl)
            from_contributors = bool(member_logins)

    for ml in member_logins[:4]:
        if requests_made >= max_requests or _state_is_blocked(state, "github", state_lock):
            break
        _inspect_user(ml, is_contributor=from_contributors)

    for repo in top_repos[readmes_checked:3]:
        if requests_made >= max_requests or _state_is_blocked(state, "github", state_lock):
            break
        _inspect_readme(repo)

    result["people"] = _dedupe_people(people)
    result["excluded_people"] = _dedupe_people(excluded)
    result["emails"] = sorted(emails)
    result["email_sources"] = email_sources
    result["source_urls"] = sorted(set(result["source_urls"]))
    result["requests_made"] = requests_made
    result["status"] = last_block_status or ("ok" if (result["people"] or result["emails"]) else "not_found")
    return result


# ---------------------------------------------------------------------------
# 2. Public Web Search Discovery (DuckDuckGo HTML/Lite + optional Brave API)
# ---------------------------------------------------------------------------

def _clean_department_phrase(raw_dept: str) -> str:
    text = re.split(r"\s+(?:&|/)\s+|,\s*", str(raw_dept or ""))[0]
    text = text.split("(")[0].strip(" .,;:")
    words = text.split()[:4]
    return " ".join(words)


def _sanitize_query_term(value: str) -> str:
    return re.sub(r'["\r\n\t]+', " ", str(value or "")).strip()[:80]


def build_search_queries(
    company_name: str,
    domain: str,
    *,
    target_role: str = "unknown",
    departments=(),
    reporting_titles=(),
    max_queries: int = 3,
) -> list[str]:
    """Build targeted founder (<30) or department hiring-manager (>=30) public search queries."""
    if max_queries <= 0:
        return []
    norm_domain = _host_without_www(domain)
    comp = _sanitize_query_term(company_name) or _brand_label(norm_domain)
    if not comp and not norm_domain:
        return []
    role = _normalize_target_role(target_role)
    queries: list[str] = []

    if role == "founder":
        if norm_domain:
            queries.append(f'"{comp}" ("founder" OR "co-founder" OR "CEO") "{norm_domain}"')
        else:
            queries.append(f'"{comp}" ("founder" OR "co-founder" OR "CEO")')
        queries.append(
            f'"{comp}" ("founder" OR "co-founder" OR "CEO") '
            f'(site:ycombinator.com OR site:wellfound.com OR site:crunchbase.com OR "announces" OR "raises")'
        )
        if norm_domain:
            queries.append(f'"@{norm_domain}" ("founder" OR "co-founder" OR "CEO" OR "CTO")')
    elif role == "hiring_manager":
        dept_phrase = ""
        for d in departments or ():
            cleaned = _clean_department_phrase(_sanitize_query_term(d))
            if cleaned and cleaned.casefold() not in {"hr", "human resources", "recruiting", "talent"}:
                dept_phrase = cleaned
                break
        if not dept_phrase and reporting_titles:
            rt = _sanitize_query_term(reporting_titles[0])
            if rt:
                queries.append(f'"{comp}" "{rt}"')
        if dept_phrase:
            queries.append(f'"{comp}" ("{dept_phrase}" ("head" OR "director" OR "manager" OR "VP"))')
            if norm_domain:
                queries.append(f'site:{norm_domain} ("{dept_phrase}" OR "team" OR "leadership" OR "newsroom" OR "press")')
                queries.append(f'"@{norm_domain}" ("{dept_phrase}" OR "director" OR "head of" OR "manager")')
        else:
            if norm_domain:
                queries.append(f'"{comp}" ("head of" OR "director" OR "VP" OR "hiring manager") "{norm_domain}"')
                queries.append(f'site:{norm_domain} ("team" OR "leadership" OR "newsroom" OR "press")')
                queries.append(f'"@{norm_domain}" ("director" OR "head of" OR "manager" OR "VP")')
            else:
                queries.append(f'"{comp}" ("head of" OR "director" OR "VP" OR "hiring manager")')
    else:
        if norm_domain:
            queries.append(f'"{comp}" ("founder" OR "co-founder" OR "CEO" OR "head of") "{norm_domain}"')
            queries.append(f'"@{norm_domain}"')
        else:
            queries.append(f'"{comp}" ("founder" OR "co-founder" OR "CEO" OR "head of")')

    return list(dict.fromkeys(queries))[:max_queries]


def _unwrap_ddg_url(href: str) -> str:
    raw = unescape(str(href or "").strip())
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/"):
        raw = "https://duckduckgo.com" + raw
    if not raw.startswith(("http://", "https://")):
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if host.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        target = (parse_qs(parsed.query).get("uddg") or [""])[0]
        if target.startswith(("http://", "https://")) and is_safe_public_url(target, resolve_dns=False):
            return target
        return ""
    return raw if is_safe_public_url(raw, resolve_dns=False) else ""


def parse_ddg_results(html: str, *, max_results: int = 10) -> list[dict]:
    """Parse DuckDuckGo HTML or Lite search results safely into [{title, url, snippet}]."""
    if not html:
        return []
    soup = BeautifulSoup(html[:MAX_HTML_BYTES], "html.parser")
    results: list[dict] = []
    seen_urls: set[str] = set()

    # HTML endpoint: <div class="result"> containing a.result__a and .result__snippet
    for node in soup.select("div.result"):
        link = node.select_one("a.result__a")
        if not link or not link.get("href"):
            continue
        url = _unwrap_ddg_url(link["href"])
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        snip_el = node.select_one(".result__snippet")
        results.append({
            "title": re.sub(r"\s+", " ", link.get_text(" ", strip=True))[:240],
            "url": url,
            "snippet": re.sub(r"\s+", " ", snip_el.get_text(" ", strip=True))[:500] if snip_el else "",
        })
        if len(results) >= max_results:
            return results

    # Lite endpoint: table rows with a.result-link and following td.result-snippet
    for link in soup.select("a.result-link"):
        href = link.get("href")
        if not href:
            continue
        url = _unwrap_ddg_url(href)
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        snippet = ""
        tr = link.find_parent("tr")
        if tr is not None:
            for sib in tr.find_next_siblings("tr", limit=2):
                snip_td = sib.select_one("td.result-snippet")
                if snip_td:
                    snippet = re.sub(r"\s+", " ", snip_td.get_text(" ", strip=True))[:500]
                    break
        results.append({
            "title": re.sub(r"\s+", " ", link.get_text(" ", strip=True))[:240],
            "url": url,
            "snippet": snippet,
        })
        if len(results) >= max_results:
            break
    return results


def parse_brave_results(payload_text: str, *, max_results: int = 10) -> list[dict]:
    """Parse Brave Search API JSON web results into [{title, url, snippet}]."""
    if not payload_text:
        return []
    try:
        data = json.loads(payload_text)
    except ValueError:
        return []
    items = ((data or {}).get("web") or {}).get("results") or []
    return _parse_search_items(items, "description", max_results)


def _parse_search_items(items, snippet_field, max_results=10):
    results: list[dict] = []
    seen_urls: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url or url in seen_urls or not is_safe_public_url(url, resolve_dns=False):
            continue
        seen_urls.add(url)
        parts = [str(item.get(snippet_field) or "").strip()]
        extras = item.get("extra_snippets") if snippet_field == "description" else None
        for extra in extras if isinstance(extras, list) else ():
            if isinstance(extra, str) and extra.strip():
                parts.append(extra.strip())
        snippet = re.sub(r"\s+", " ", " | ".join(p for p in parts if p))[:700]
        results.append({
            "title": re.sub(r"\s+", " ", str(item.get("title") or "")).strip()[:240],
            "url": url,
            "snippet": snippet,
        })
        if len(results) >= max_results:
            break
    return results


def _has_conflicting_company_domain(text: str, url: str, domain: str) -> bool:
    norm_domain = _host_without_www(domain)
    if not norm_domain:
        return False
    if _url_path_mentions_domain(url, norm_domain) or _text_mentions_domain(text, norm_domain):
        return False
    for match in _DOMAIN_TOKEN_RE.finditer(text or ""):
        cand = _host_without_www(match.group(0))
        if not cand or _is_platform_host(cand) or _is_trusted_search_host(cand):
            continue
        if cand.endswith(_SKIP_EXTENSIONS):
            continue
        if not _is_same_or_subdomain(cand, norm_domain):
            # Another unrelated company domain is mentioned instead of ours -> homonym risk.
            return True
    return False


def result_matches_company(result: dict, company_name: str, domain: str) -> bool:
    """Strictly verify a search result ties to the target company/domain (reject homonyms)."""
    norm_domain = _host_without_www(domain)
    url = str(result.get("url") or "")
    title = str(result.get("title") or "")
    snippet = str(result.get("snippet") or "")
    combined = f"{title} {snippet}"

    if norm_domain and (_url_matches_company_domain(url, norm_domain) or _text_mentions_domain(combined, norm_domain) or _url_path_mentions_domain(url, norm_domain)):
        return True

    if not _text_mentions_company_name(combined, company_name, norm_domain):
        return False

    if _has_conflicting_company_domain(combined, url, norm_domain):
        return False

    norm_name = _normalize_company_name(company_name)
    tokens = norm_name.split()
    host = _extract_host_from_maybe_url(url)
    # Single short word company names ("Apex", "Bolt", "Nova") require a domain tie-in.
    if len(tokens) <= 1 and len(norm_name) <= 6:
        return False
    if _is_trusted_search_host(host):
        return True
    return False


class SearchBudget:
    """One shared gate per API across all domain workers in a run."""

    def __init__(self, usage=None):
        self.usage = usage
        self.remaining = {"tinysearch": 150, "tavily": 30, "exa": 35, "brightdata": 100,
                          "tinyfetch": 60, "firecrawl": 10}
        self.locks = {name: threading.Lock() for name in self.remaining}
        self.stopped = {}
        self.failures = {}
        self.next_start = {}
        self.ddg_lock = threading.Lock()
        self.ddg_next_start = 0.0

    def search(self, provider, key, query, *, deadline, sleep_fn, **http):
        # Serialize per provider so a 429 also stops already queued workers.
        with self.locks[provider]:
            if provider in self.stopped:
                return self.stopped[provider], None
            if not self.remaining[provider]:
                return "budget_exhausted", None
            now = time.monotonic()
            delay = max(0, self.next_start.get(provider, 0) - now)
            if deadline is not None and now + delay >= deadline:
                return "timeout", None
            if delay and sleep_fn:
                sleep_fn(delay)
            if self.usage and not self.usage.reserve(provider):
                return "budget_exhausted", None
            self.next_start[provider] = time.monotonic() + (2.1 if provider.startswith("tiny") else 1.1)
            self.remaining[provider] -= 1
            params = None
            headers = {"Authorization": f"Bearer {key}"}
            if provider == "tinysearch":
                endpoint = "https://api.search.tinyfish.ai/"
                headers, params, payload = {"X-API-Key": key}, {"query": query}, None
            elif provider == "tavily":
                endpoint = "https://api.tavily.com/search"
                payload = {"query": query, "search_depth": "basic", "max_results": 10}
            elif provider == "exa":
                endpoint = "https://api.exa.ai/search"
                headers = {"x-api-key": key}
                payload = {"query": query, "type": "lite", "numResults": 8,
                           "contents": {"highlights": {"maxCharacters": 650}}}
            elif provider == "brightdata":
                endpoint = "https://api.brightdata.com/request"
                payload = {"zone": key[1], "format": "raw",
                           "url": "https://www.google.com/search?brd_json=1&q=" + quote_plus(query)}
                headers = {"Authorization": f"Bearer {key[0]}"}
            elif provider == "tinyfetch":
                endpoint = "https://api.fetch.tinyfish.ai/"
                headers, payload = {"X-API-Key": key}, {"urls": [query]}
            elif provider == "firecrawl":
                endpoint = "https://api.firecrawl.dev/v2/scrape"
                payload = {"url": query, "formats": ["markdown"], "onlyMainContent": True}
            else:
                raise ValueError("Unknown provider")
            status, code, _, body, _ = _http_request(
                endpoint, headers=headers, params=params, json_body=payload,
                deadline=deadline, max_redirects=0, max_bytes=MAX_JSON_BYTES,
                check_captcha_body=False, **http,
            )
            if code == 401:
                status = "auth_failed"
            elif code in (402, 432, 433):
                status = "quota_exhausted"
            if status == "ok":
                try:
                    data = json.loads(body)
                    if provider in {"tinyfetch", "firecrawl"}:
                        if provider == "tinyfetch":
                            page = data["results"][0]
                            final = page.get("final_url") or page["url"]
                            content = page.get("text")
                        else:
                            page = data["data"]
                            final = page["metadata"]["url"]
                            content = page.get("markdown")
                        final_origin = _url_origin(final)
                        query_origin = _url_origin(query)
                        same_site = _host_without_www(final_origin[1]) == _host_without_www(query_origin[1])
                        if not same_site or not isinstance(content, str):
                            return "no_results", None
                        self.failures[provider] = 0
                        return "ok", content[:60000]
                    items = data["organic" if provider == "brightdata" else "results"]
                    if provider == "brightdata":
                        items = [dict(i, url=i.get("link"), snippet=i.get("description")) for i in items]
                    if provider == "exa":
                        items = [dict(i, snippet=" ".join(i.get("highlights") or [])) for i in items]
                    if isinstance(items, list):
                        self.failures[provider] = 0
                        return "ok", _parse_search_items(items, "content" if provider == "tavily" else "snippet")
                except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                    if provider in {"tinyfetch", "firecrawl"}:
                        return "no_results", None
                status = "invalid_response"
            # Tolerate a single transient timeout/5xx error before tripping the run-wide breaker.
            if status in {"timeout", "error"} and code not in (301, 302, 303, 307, 308, 401, 402, 403, 429, 432, 433):
                self.failures[provider] = self.failures.get(provider, 0) + 1
                if self.failures[provider] < 2:
                    return status, None
            self.stopped[provider] = status
            return status, None


def discover_web_search(
    domain: str,
    company_name: str = "",
    *,
    target_role: str = "unknown",
    departments=(),
    reporting_titles=(),
    planned_queries=(),
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    safe_hosts: dict | None = None,
    brave_api_key: str | None = None,
    env=None,
    ddg_endpoint: str = "html",
    max_queries: int = 3,
    min_delay_sec: float = 1.5,
    deadline: float | None = None,
    cache: dict | None = None,
    state: dict | None = None,
    state_lock=None,
    sleep_fn=time.sleep,
) -> dict:
    """Share the domain query cap across configured search providers."""
    norm_domain = _host_without_www(domain)
    env_map = os.environ if env is None else env
    brave_key = brave_api_key if brave_api_key is not None else (env_map.get("BRAVE_SEARCH_API_KEY") or "").strip() or None
    keys = {name: (env_map.get(var) or "").strip() for name, var in (
        ("tinysearch", "TINYFISH_API_KEY"), ("exa", "EXA_API_KEY"), ("tavily", "TAVILY_API_KEY")
    )}
    apis = [name for name, key in keys.items() if key]
    if env_map.get("BRIGHT_DATA_API_KEY") and env_map.get("BRIGHT_DATA_ZONE"):
        keys["brightdata"] = (env_map["BRIGHT_DATA_API_KEY"], env_map["BRIGHT_DATA_ZONE"])
        apis.insert(1 if "tinysearch" in apis else 0, "brightdata")
    legacy = "brave" if brave_key else "ddg"
    provider = apis[0] if apis else legacy
    budget = (state if state is not None else {}).setdefault("search_budget", SearchBudget())
    api_statuses = {}
    max_q = max(0, min(int(max_queries or 0), 6))
    queries = list(planned_queries[:max_q]) or build_search_queries(
        company_name, norm_domain, target_role=target_role,
        departments=departments, reporting_titles=reporting_titles, max_queries=max_q,
    )
    if apis and target_role == "unknown" and max_q >= 3:
        queries = [*queries[:2], f'site:{norm_domain} ("we employ" OR "employees" OR "team members")']
    if apis and not planned_queries and target_role in {"founder", "hiring_manager"} and max_q >= 3:
        dept = next((_clean_department_phrase(d) for d in departments if d and d not in {"HR", "Recruiting"}), "")
        title = "founder" if target_role == "founder" else (dept or "hiring manager")
        li_query = f'site:linkedin.com/in/ "{_sanitize_query_term(company_name) or norm_domain}" "{_sanitize_query_term(title)}"'
        if li_query not in queries:
            if len(queries) < max_q:
                queries.append(li_query)
            elif len(queries) >= 3:
                queries[2] = li_query
    out = {
        "provider": provider,
        "people": [],
        "excluded_people": [],
        "emails": [],
        "email_sources": {},
        "company_linkedin_url": None,
        "search_results": [],
        "source_urls": [],
        "queries_run": [],
        "status": "skipped",
    }
    if not queries or not norm_domain:
        return out

    if not apis and _state_is_blocked(state, provider, state_lock):
        out["status"] = "blocked"
        return out

    req_cache = cache if cache is not None else {}
    people: list[dict] = []
    excluded: list[dict] = []
    emails: set[str] = set()
    email_sources: dict[str, str] = {}
    matched_results: list[dict] = []
    source_urls: set[str] = set()
    company_linkedin: str | None = None
    last_status = "no_results"
    _company_tokens(company_name, norm_domain)

    for idx, query in enumerate(queries):
        if deadline is not None and time.monotonic() >= deadline:
            last_status = "timeout"
            break
        parsed = None
        # Reserve the last query for a different index when no leads surfaced.
        if idx and idx == len(queries) - 1 and len(apis) > 1 and not (people or emails):
            apis.pop(0)
        while apis:
            provider = apis[0]
            cache_key = (provider, query)
            if cache_key in req_cache:
                parsed = req_cache[cache_key]
                st = "ok"
            else:
                st, parsed = budget.search(
                    provider, keys[provider], query, deadline=deadline, sleep_fn=sleep_fn,
                    session=session, fetch_fn=fetch_fn, is_safe_url=is_safe_url, safe_hosts=safe_hosts,
                )
                if st == "ok":
                    out["queries_run"].append(query)
                    req_cache[cache_key] = parsed
            if parsed or (st != "ok" and api_statuses.get(provider) != "ok"):
                api_statuses[provider] = st
            elif provider not in api_statuses:
                api_statuses[provider] = "no_results"
            if st != "ok":
                apis.pop(0)
                last_status = st
            if parsed is not None:
                break
        if parsed is None:
            provider = legacy
            if provider == "ddg" and str(env_map.get("SKIP_DDG") or "").strip().lower() in {"1", "true", "yes"}:
                last_status = "skipped"
                break
            if _state_is_blocked(state, provider, state_lock):
                last_status = "blocked"
                break
            if provider == "ddg" and state is not None:
                cache_check_key = (provider, ddg_endpoint, query)
                if cache_check_key not in req_cache and min_delay_sec > 0 and sleep_fn is not None:
                    with budget.ddg_lock:
                        now = time.monotonic()
                        wait = budget.ddg_next_start - now
                        if wait > 0:
                            sleep_fn(wait)
                        elif idx > 0:
                            sleep_fn(min_delay_sec)
                        budget.ddg_next_start = time.monotonic() + min_delay_sec
            elif idx > 0 and min_delay_sec > 0 and sleep_fn is not None:
                cache_check_key = (provider, ddg_endpoint, query)
                if cache_check_key not in req_cache:
                    sleep_fn(min_delay_sec)

            cache_key = (provider, ddg_endpoint, query)
            if cache_key in req_cache:
                st, body = req_cache[cache_key]
            else:
                if provider == "brave":
                    st, _code, _hdrs, body, _final = _http_request(
                        BRAVE_SEARCH_URL,
                        session=session,
                        fetch_fn=fetch_fn,
                        is_safe_url=is_safe_url,
                        safe_hosts=safe_hosts,
                        headers={"Accept": "application/json", "X-Subscription-Token": brave_key},
                        params={"q": query, "count": 10},
                        max_bytes=MAX_JSON_BYTES,
                        deadline=deadline,
                        check_captcha_body=False,
                    )
                else:
                    endpoint_url = DDG_LITE_URL if ddg_endpoint == "lite" else DDG_HTML_URL
                    st, _code, _hdrs, body, _final = _http_request(
                        endpoint_url,
                        session=session,
                        fetch_fn=fetch_fn,
                        is_safe_url=is_safe_url,
                        safe_hosts=safe_hosts,
                        params={"q": query},
                        max_bytes=MAX_HTML_BYTES,
                        deadline=deadline,
                    )
                if st == "ok":
                    req_cache[cache_key] = (st, body)
                    out["queries_run"].append(query)

            if st in {"blocked", "rate_limited", "captcha"}:
                _state_mark_blocked(state, provider, state_lock)
                last_status = st
                break
            if st in {"timeout", "error"} and (deadline is None or time.monotonic() < deadline):
                if _state_bump_failure(state, provider, state_lock, threshold=2):
                    last_status = st
                    break
                last_status = st
                continue
            if st != "ok":
                last_status = st
                continue
            _state_reset_failure(state, provider, state_lock)

            parsed = parse_brave_results(body) if provider == "brave" else parse_ddg_results(body)
        if parsed:
            last_status = "ok"

        for res in parsed:
            if not result_matches_company(res, company_name, norm_domain):
                continue
            matched_results.append(res)
            res_url = res["url"]
            title = res["title"]
            snippet = res["snippet"]

            # Capture company LinkedIn URL only from a verified matching result URL.
            if not company_linkedin:
                m_li = _LINKEDIN_COMPANY_RE.search(res_url)
                if m_li:
                    company_linkedin = _clean_linkedin(m_li.group(0)) or None

            page_li = None
            if _LINKEDIN_IN_RE.match(res_url):
                page_li = _clean_linkedin(res_url) or None

            combined_text = f"{title}\n{snippet}"
            p_res, ex_res, em_res = _extract_people_from_text_block(
                combined_text,
                company_name=company_name,
                domain=norm_domain,
                provider="web_search",
                source_url=res_url,
                departments=departments,
                page_linkedin_url=page_li,
                allow_founders=(_normalize_target_role(target_role) == "founder"),
            )
            # Only attach a LinkedIn /in/ profile URL when slug matches the person's name.
            if page_li:
                for person in p_res:
                    if not person.get("linkedin_url") and _linkedin_matches_person(page_li, person.get("name")):
                        person["linkedin_url"] = page_li
                        break
            if p_res or ex_res or em_res:
                source_urls.add(res_url)
            people.extend(p_res)
            excluded.extend(ex_res)
            for em in em_res:
                emails.add(em)
                email_sources.setdefault(em, res_url)

    winning_provider = next((p for p, st in api_statuses.items() if st == "ok"), provider)
    out["provider"] = winning_provider
    out["api_statuses"] = api_statuses
    out["people"] = _rank_people(_dedupe_people(people), target_role, departments)
    out["excluded_people"] = _dedupe_people(excluded)
    out["emails"] = sorted(emails)
    out["email_sources"] = email_sources
    out["company_linkedin_url"] = company_linkedin
    out["search_results"] = matched_results
    out["source_urls"] = sorted(source_urls)
    if out["people"] or out["emails"]:
        out["status"] = "ok"
    else:
        out["status"] = last_status
    return out


# ---------------------------------------------------------------------------
# 3. Lightweight Press-Release / Newsroom / Sitemap Hint Extractor
# ---------------------------------------------------------------------------

def extract_press_release_contacts(
    html: str,
    source_url: str,
    *,
    company_name: str = "",
    domain: str = "",
    departments=(),
) -> dict:
    """Extract role-attributed company contacts (never journalists/PR agencies) from press HTML."""
    norm_domain = _host_without_www(domain)
    out = {
        "people": [],
        "excluded_people": [],
        "emails": [],
        "email_sources": {},
        "company_linkedin_url": None,
    }
    if not html or not norm_domain:
        return out
    soup = BeautifulSoup(html[:MAX_HTML_BYTES], "html.parser")
    company_li = None
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if href.lower().startswith("mailto:"):
            addr = href[7:].split("?", 1)[0]
            cleaned = _clean_strict_email(addr, norm_domain)
            if cleaned and cleaned not in a.get_text().lower():
                a.append(" " + cleaned)
        elif not company_li and "linkedin.com/company/" in href.lower():
            if _url_matches_company_domain(source_url, norm_domain):
                company_li = _clean_linkedin(href) or None

    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    for block in soup.find_all([
        "p", "div", "li", "br", "tr", "section", "article",
        "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd", "hr", "header", "footer", "blockquote",
    ]):
        block.insert_before("\n")
        block.insert_after("\n")
    text = soup.get_text(" ")

    # Confirm page relates to the target company/domain before extracting (reject homonyms).
    page_ok = result_matches_company(
        {"url": source_url, "title": "", "snippet": text[:4000]},
        company_name,
        norm_domain,
    ) or _url_matches_company_domain(source_url, norm_domain)
    if not page_ok:
        return out

    people, excluded, emails = _extract_people_from_text_block(
        text,
        company_name=company_name,
        domain=norm_domain,
        provider="web_press_release",
        source_url=source_url,
        departments=departments,
        skip_pr_boilerplate=True,
    )
    # Only include mailto addresses already bound to non-PR lines (emails returned above).
    email_sources = {em: source_url for em in emails}
    out["people"] = _dedupe_people(people)
    out["excluded_people"] = _dedupe_people(excluded)
    out["emails"] = sorted(set(emails))
    out["email_sources"] = email_sources
    out["company_linkedin_url"] = company_li
    return out


def extract_sitemap_contact_urls(
    xml_text: str,
    domain: str,
    *,
    departments=(),
    manager_names=(),
    max_urls: int = 8,
) -> list[str]:
    """Extract ranked same-domain newsroom/press/leadership/people URL hints from sitemap XML."""
    norm_domain = _host_without_www(domain)
    if not xml_text or not norm_domain or max_urls <= 0:
        return []
    locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml_text[:MAX_HTML_BYTES], re.I)
    dept_tokens = {
        tok for d in (departments or ())
        for tok in re.findall(r"[a-z]{3,}", str(d).lower())
        if tok not in {"and", "the", "for", "services", "solutions", "engineering"}
    }
    name_slugs = {
        re.sub(r"[^a-z0-9]+", "-", str(n).casefold()).strip("-")
        for n in (manager_names or ())
        if n and len(str(n).strip()) >= 5
    }
    ranked: list[tuple[int, str]] = []
    seen: set[str] = set()
    for raw in locs:
        url = unescape(raw.strip())
        if not is_safe_public_url(url, resolve_dns=False):
            continue
        if not _is_same_or_subdomain(urlparse(url).hostname or "", norm_domain):
            continue
        low = url.lower()
        if any(low.split("?", 1)[0].endswith(ext) for ext in _SKIP_EXTENSIONS):
            continue
        if url in seen:
            continue
        path = urlparse(url).path.lower()
        score = 0
        if any(slug and slug in path for slug in name_slugs):
            score += 5
        if _SITEMAP_CONTACT_HINT_RE.search(path):
            score += 3
        if dept_tokens and any(tok in path for tok in dept_tokens):
            score += 2
        if score > 0:
            seen.add(url)
            ranked.append((score, url))
    ranked.sort(key=lambda pair: (-pair[0], len(pair[1]), pair[1]))
    return [url for _, url in ranked[:max_urls]]


def discover_press_release_hints(
    urls: list[str],
    *,
    company_name: str,
    domain: str,
    departments=(),
    manager_names=(),
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    safe_hosts: dict | None = None,
    max_pages: int = 3,
    deadline: float | None = None,
    state: dict | None = None,
    env=None,
) -> dict:
    """Fetch up to max_pages public press/newsroom/sitemap URLs discovered in search results."""
    norm_domain = _host_without_www(domain)
    out = {
        "people": [],
        "excluded_people": [],
        "emails": [],
        "email_sources": {},
        "company_linkedin_url": None,
        "sitemap_urls": [],
        "source_urls": [],
        "pages_fetched": 0,
        "status": "skipped",
    }
    if not urls or not norm_domain or max_pages <= 0:
        return out

    candidates: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        u = str(raw or "").strip()
        if not u or u in seen or not is_safe_public_url(u, resolve_dns=False):
            continue
        parsed = urlparse(u)
        if parsed.path.lower().endswith(_SKIP_EXTENSIONS):
            continue
        host = _host_without_www(parsed.hostname or "")
        if _is_skip_press_host(host):
            continue
        seen.add(u)
        candidates.append(u)

    # Prefer same-domain newsroom/press/sitemap URLs first.
    candidates.sort(key=lambda u: (
        not _url_matches_company_domain(u, norm_domain),
        not bool(_SITEMAP_CONTACT_HINT_RE.search(urlparse(u).path) or u.lower().endswith(".xml")),
    ))
    candidates = candidates[:max_pages]
    if not candidates:
        return out

    people: list[dict] = []
    excluded: list[dict] = []
    emails: set[str] = set()
    email_sources: dict[str, str] = {}
    sitemap_urls: list[str] = []
    source_urls: list[str] = []
    company_li: str | None = None
    last_status = "no_results"
    pages_fetched = 0

    for u in candidates:
        if deadline is not None and time.monotonic() >= deadline:
            last_status = "timeout"
            break
        st, _code, hdrs, body, final_url = _http_request(
            u,
            session=session,
            fetch_fn=fetch_fn,
            is_safe_url=is_safe_url,
            safe_hosts=safe_hosts,
            max_bytes=MAX_HTML_BYTES,
            deadline=deadline,
        )
        pages_fetched += 1
        if st in {"rate_limited", "captcha", "blocked"}:
            last_status = st
            continue
        if st != "ok" or not body:
            if last_status == "no_results":
                last_status = st
            continue
        ctype = next((str(v).lower() for k, v in (hdrs or {}).items() if str(k).lower() == "content-type"), "")
        if final_url.lower().endswith(".xml") or "xml" in ctype or "<urlset" in body[:500].lower():
            hints = extract_sitemap_contact_urls(
                body, norm_domain, departments=departments, manager_names=manager_names
            )
            sitemap_urls.extend(hints)
            if hints:
                source_urls.append(final_url)
                last_status = "ok"
            continue
        is_company_page = (
            _is_same_or_subdomain(_host_without_www(urlparse(final_url).hostname or ""), norm_domain)
            and bool(re.search(
                r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:about(?:-us|/company)?|company|who-we-are|om-oss|ueber-uns|uber-uns|a-propos)/?$",
                urlparse(final_url).path,
                re.I,
            ))
        )
        raw_soup = BeautifulSoup(body, "html.parser")
        for noisy in raw_soup(["script", "style", "noscript", "template"]):
            noisy.decompose()
        visible_text = raw_soup.get_text(" ", strip=True)
        if is_company_page:
            out.setdefault("company_pages", []).append((final_url, visible_text[:16000]))
        parsed = extract_press_release_contacts(
            body, final_url, company_name=company_name, domain=norm_domain, departments=departments
        )
        # Render only sparse, successfully fetched first-party pages. Never retry blocks.
        if (not parsed["people"] and not parsed["emails"] and not parsed["excluded_people"]
                and _url_matches_company_domain(final_url, norm_domain)
                and _SITEMAP_CONTACT_HINT_RE.search(urlparse(final_url).path)
                and not urlparse(final_url).query and final_url.startswith("https://")
                and len(visible_text) < 600
                and state is not None and "search_budget" in state):
            config = os.environ if env is None else env
            for name, secret in (("tinyfetch", "TINYFISH_API_KEY"), ("firecrawl", "FIRECRAWL_API_KEY")):
                if not config.get(secret):
                    continue
                label, content = state["search_budget"].search(
                    name, config[secret], final_url, deadline=deadline, sleep_fn=time.sleep,
                    session=session, fetch_fn=fetch_fn, is_safe_url=is_safe_url, safe_hosts=safe_hosts)
                out.setdefault("render_statuses", {})[name] = label
                if label != "ok" or not content:
                    break
                if is_company_page:
                    pages = out.setdefault("company_pages", [])
                    pages[:] = [(u, t) for u, t in pages if u != final_url]
                    pages.append((final_url, content[:16000]))
                # Expand markdown links like [Name](mailto:a@b) or [Profile](https://linkedin.com/in/x).
                expanded = re.sub(
                    r"\[([^\]]{0,80})\]\(((?:mailto:|https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/)[^)\s]+)\)",
                    lambda m: f"{m.group(1)} ({m.group(2)})",
                    content,
                    flags=re.I,
                )
                parsed = extract_press_release_contacts(
                    expanded, final_url, company_name=company_name, domain=norm_domain, departments=departments)
                if parsed["people"] or parsed["emails"] or parsed["excluded_people"]:
                    break
        if parsed["people"] or parsed["emails"] or parsed["excluded_people"]:
            source_urls.append(final_url)
            last_status = "ok"
        people.extend(parsed["people"])
        excluded.extend(parsed["excluded_people"])
        for em in parsed["emails"]:
            emails.add(em)
            email_sources.setdefault(em, final_url)
        if not company_li and parsed["company_linkedin_url"]:
            company_li = parsed["company_linkedin_url"]

    out["people"] = _dedupe_people(people)
    out["excluded_people"] = _dedupe_people(excluded)
    out["emails"] = sorted(emails)
    out["email_sources"] = email_sources
    out["company_linkedin_url"] = company_li
    out["sitemap_urls"] = list(dict.fromkeys(sitemap_urls))
    out["source_urls"] = sorted(set(source_urls))
    out["pages_fetched"] = pages_fetched
    out["status"] = "ok" if (out["people"] or out["emails"] or out["sitemap_urls"]) else last_status
    return out


# ---------------------------------------------------------------------------
# 4. Top-level Entry Point (aligned with @integrator contract #10)
# ---------------------------------------------------------------------------

def discover_web_contacts(
    domain: str,
    company_name: str = "",
    *,
    target_role: str = "unknown",
    departments=(),
    manager_names=(),
    reporting_titles=(),
    planned_queries=(),
    session=None,
    fetch_fn=None,
    is_safe_url=None,
    max_queries: int = 3,
    max_github_requests: int = 6,
    max_press_pages: int = 3,
    deadline: float | None = None,
    env=None,
    enable_github: bool = True,
    enable_search: bool = True,
    enable_press_fetch: bool = True,
    ddg_endpoint: str = "html",
    min_search_delay_sec: float = 1.5,
    cache: dict | None = None,
    state: dict | None = None,
    state_lock=None,
    sleep_fn=time.sleep,
) -> dict:
    """Discover founders (<30) or department hiring managers (>=30) from free public web sources.

    Matches the canonical contract: returns unverified/review-only leads with exact
    source_url and snippet evidence, zero recruiter/HR targets, and graceful status reporting.
    """
    norm_domain = _host_without_www(domain)
    norm_role = _normalize_target_role(target_role)
    safe_hosts: dict = {}
    run_cache = cache if cache is not None else {}
    run_state = state if state is not None else {}

    all_people: list[dict] = []
    all_excluded: list[dict] = []
    all_emails: set[str] = set()
    email_sources: dict[str, str] = {}
    source_urls: set[str] = set()
    statuses: dict[str, str] = {}
    company_linkedin: str | None = None
    github_org = None
    sitemap_urls: list[str] = []
    queries_run: list[str] = []

    if not norm_domain:
        return {
            "people": [],
            "excluded_people": [],
            "emails": [],
            "email_sources": {},
            "excluded_emails": [],
            "company_linkedin_url": None,
            "source_urls": [],
            "statuses": {"github": "skipped", "search": "skipped", "press": "skipped"},
            "github_org": None,
            "sitemap_urls": [],
            "queries_run": [],
        }

    owns_session = False
    if fetch_fn is None and session is None:
        session = _make_default_session()
        owns_session = True

    try:
        if enable_github and max_github_requests > 0:
            gh = discover_github(
                norm_domain,
                company_name,
                departments=departments,
                session=session,
                fetch_fn=fetch_fn,
                is_safe_url=is_safe_url,
                safe_hosts=safe_hosts,
                env=env,
                max_requests=max_github_requests,
                deadline=deadline,
                cache=run_cache,
                state=run_state,
                state_lock=state_lock,
            )
            statuses["github"] = gh["status"]
            github_org = gh["github_org"]
            all_people.extend(gh["people"])
            all_excluded.extend(gh["excluded_people"])
            all_emails.update(gh["emails"])
            email_sources.update(gh["email_sources"])
            source_urls.update(gh["source_urls"])
        else:
            statuses["github"] = "skipped"

        search_urls_for_press: list[str] = []
        company_pages = []
        if enable_search and max_queries > 0:
            ws = discover_web_search(
                norm_domain,
                company_name,
                target_role=norm_role,
                departments=departments,
                reporting_titles=reporting_titles,
                planned_queries=planned_queries,
                session=session,
                fetch_fn=fetch_fn,
                is_safe_url=is_safe_url,
                safe_hosts=safe_hosts,
                env=env,
                ddg_endpoint=ddg_endpoint,
                max_queries=max_queries,
                min_delay_sec=min_search_delay_sec,
                deadline=deadline,
                cache=run_cache,
                state=run_state,
                state_lock=state_lock,
                sleep_fn=sleep_fn,
            )
            statuses.update(ws.get("api_statuses", {}))
            if ws["provider"] not in statuses:
                statuses[ws["provider"]] = ws["status"]
            all_people.extend(ws["people"])
            all_excluded.extend(ws["excluded_people"])
            for em in ws["emails"]:
                all_emails.add(em)
                email_sources.setdefault(em, ws["email_sources"].get(em, ""))
            source_urls.update(ws["source_urls"])
            queries_run.extend(ws["queries_run"])
            if not company_linkedin and ws["company_linkedin_url"]:
                company_linkedin = ws["company_linkedin_url"]
            search_urls_for_press = [
                r["url"] for r in ws["search_results"]
                if r.get("url")
            ]
        else:
            statuses["search"] = "skipped"

        if enable_press_fetch and max_press_pages > 0 and search_urls_for_press:
            pr = discover_press_release_hints(
                search_urls_for_press,
                company_name=company_name,
                domain=norm_domain,
                departments=departments,
                manager_names=manager_names,
                session=session,
                fetch_fn=fetch_fn,
                is_safe_url=is_safe_url,
                safe_hosts=safe_hosts,
                max_pages=max_press_pages,
                deadline=deadline,
                state=run_state, env=env,
            )
            company_pages = pr.get("company_pages") or []
            statuses.update(pr.get("render_statuses", {}))
            statuses["press"] = pr["status"]
            all_people.extend(pr["people"])
            all_excluded.extend(pr["excluded_people"])
            for em in pr["emails"]:
                all_emails.add(em)
                email_sources.setdefault(em, pr["email_sources"].get(em, ""))
            source_urls.update(pr["source_urls"])
            sitemap_urls.extend(pr["sitemap_urls"])
            if not company_linkedin and pr["company_linkedin_url"]:
                company_linkedin = pr["company_linkedin_url"]
        else:
            statuses["press"] = "skipped"
    finally:
        if owns_session:
            try:
                session.close()
            except Exception:
                pass

    excluded_deduped = _dedupe_people(all_excluded)
    excluded_emails = sorted({p["email"] for p in excluded_deduped if p.get("email")})
    excluded_email_set = set(excluded_emails)

    # Ensure no recruiter/HR email ever leaks into actionable people or emails.
    clean_people = []
    for p in _dedupe_people(all_people):
        if _is_recruiter_or_hr(p.get("title") or ""):
            excluded_deduped.append(p)
            if p.get("email"):
                excluded_email_set.add(p["email"])
            continue
        if p.get("email") in excluded_email_set:
            p["email"] = None
            p["email_status"] = "unknown"
        if not (p.get("name") or p.get("email") or p.get("linkedin_url")):
            continue
        clean_people.append(p)

    clean_people = _rank_people(clean_people, norm_role, departments)
    clean_emails = sorted(em for em in all_emails if em not in excluded_email_set)
    clean_email_sources = {em: url for em, url in email_sources.items() if em in clean_emails and url}

    return {
        **({"company_pages": company_pages} if company_pages else {}),
        "people": clean_people,
        "excluded_people": _dedupe_people(excluded_deduped),
        "emails": clean_emails,
        "email_sources": clean_email_sources,
        "excluded_emails": sorted(excluded_email_set),
        "company_linkedin_url": company_linkedin,
        "source_urls": sorted(u for u in source_urls if u),
        "statuses": statuses,
        "github_org": github_org,
        "sitemap_urls": sitemap_urls,
        "queries_run": queries_run,
    }
