"""Find a founder (<30) or the hiring manager for each live board listing."""

import argparse
import concurrent.futures
import hashlib
import ipaddress
import json
import os
import queue
import re
import socket
import sys
import threading
import time
import unicodedata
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
    company_size,
    department_match,
    job_department,
    link_listing_contacts,
    matches_target,
    provider_rank,
    published_name_matches,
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
from enrichment_usage import Usage
from getprospect import GetProspect, backfill
from free_headcount import lookup_free_headcount
from llm_extract import PROMPT_VERSION, build_extractor, extract_with_llm
from outreach_exports import CSV_FIELDS as CSV_FIELDS
from outreach_exports import EMAIL_FIELDS, JOB_FIELDS, annotate_queue, job_export, recipient_rows, write_csv
from outreach_priority import (
    build_company_dept_gaps,
    build_priority_queue,
    priority_summary_metrics,
    write_priority_csv,
    write_priority_gaps_csv,
)
from publishing import company_domain
from scraper_utils import fetch_all_rows as _fetch_all_rows, retry_call
from spa_extract import extract_spa_data, probe_spa_cms
from responsibility import search_plan, scope_match
from web_discovery import SearchBudget, discover_web_contacts

USER_AGENT = "GFIContactEnrichment/1.0 (+https://growthforimpact.co)"
DEFAULT_REFRESH_DAYS = 90
DEFAULT_MAX_WORKERS = 6
DEFAULT_CRAWL_DEADLINE_SEC = 60.0
DEFAULT_RUN_BUDGET_SEC = 16 * 60
LLM_STEP_BUDGET_SEC = 8 * 60
DEFAULT_APOLLO_MAX_ORG_ENRICH = 10
DEFAULT_APOLLO_MAX_CREDITS_PER_RUN = 15
DEFAULT_HUNTER_MAX_429_RETRIES = 3
DEFAULT_HUNTER_MIN_INTERVAL_SEC = 0.25
MAX_LLM_CACHE_ENTRIES = 40
UNKNOWN_CHECK_RETRY_DAYS = 7
CONFLICT_COOLDOWN_DAYS = 14
_STRICT_LLM_JD_RE = re.compile(
    r"@|\b(?:report(?:s|ing)?\s+to|hiring\s+manager|founder|co[\s\-]?founder|"
    r"head\s+of|director\s+of|vp\s+of|directeur|directrice|responsable|interlocuteur|"
    r"ansprechpartner(?:in)?|gesch[aä]ftsf[uü]hrer(?:in)?|kontaktperson|"
    r"yhteyshenkil[oö]|rekryterande|rekrytoiva|rekruttering)\b",
    re.I,
)
WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"
MAX_PAGE_BYTES = 1536 * 1024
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
    r"/(?:case[\-_]?stud(?:y|ies)|blogs?|news|articles?|stor(?:y|ies)|events?|webinars?|"
    r"podcasts?|whitepapers?|resources?|insights?|portfolio|clients?|customers?|"
    r"testimonials?|projects?|gallery|videos?|media|skilldevelopment|accelerators?|"
    r"startups?|partners?|services?|solutions?|products?|software|waste[\-_]types?|"
    r"(?:our[\-_])?locations?|awards?|ethics|"
    r"company[\-_]reporting|grants?|employee[\-_]stories|our[\-_]responsibility|"
    r"fellows?|automation[\-_]systems)(?:/|$|-)",
    re.I,
)
_HEADCOUNT_ALLOWED_PATH_RE = re.compile(
    r"^/(?:(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:about|about-us|company|our-story|mission|"
    r"careers?|jobs?|karriere|karri[aä]r|ueber-uns|über-uns|who-we-are|"
    r"om[\s\-]?oss|om[\s\-]?os|meista|a[\s\-]?propos|unternehmen|"
    r"governance|investors?|investor[\-_]relations|annual[\-_]reports?|"
    r"sustainability[\-_]reports?|esg[\-_]reports?)(?:/[a-z0-9\-_]+){0,2})?/?$",
    re.I,
)
_LOCALE_PREFIX_RE = re.compile(r"^/([a-z]{2}(?:-[a-z]{2})?)(?:/|$)", re.I)
_SPA_MARKER_RE = re.compile(
    r"(?:id=[\"'](?:root|app|__next|__nuxt)[\"']|data-reactroot|__NEXT_DATA__)",
    re.I,
)
_SPA_EXTRACT_MARKER_RE = re.compile(
    r"(?:__NEXT_DATA__|__next_f|__NUXT|__sveltekit|__remixContext|__remixRouterData|"
    r"<astro-island|___pageData|pageData|application/json|wp-json|wp-content|_next/static|"
    r"data-reactroot|id=[\"'](?:root|app|__next|__nuxt)[\"'])",
    re.I,
)
_SITEMAP_CHILD_PREFER_RE = re.compile(
    r"(?:page|team|about|company|corporate|people|leader|exec|management|en[-_/.])",
    re.I,
)
_SITEMAP_CHILD_SKIP_RE = re.compile(
    r"(?:blog|news|post|article|press|product|service|career|job|tag|category|author|attachment)",
    re.I,
)
_WIKIDATA_NON_ORG_DESC_RE = re.compile(
    r"\b(?:motorcycle|electric\s+scooter|video\s+game|album|film|movie|song|"
    r"television\s+series|novel|magazine|book|disambiguation|wikimedia)\b",
    re.I,
)
_DISCOVERY_TIER1_RE = re.compile(
    r"/(?:team|our-team|meet-the-team|leadership|leadership-team|leaders|founders?|"
    r"people|our-people|management|our-management|executives|execs|who-we-are|board|impressum|"
    r"ledarskap|ledningsgrupp|ledelse|johto|notre[\s\-]?equipe|leitung|styrning)(?:/|\s|$)|"
    r"\b(?:our\s+team|team|leadership|founders?|meet\s+the\s+team|our\s+people|impressum|who\s+we\s+are|"
    r"ledarskap|ledningsgrupp|ledelse|johtoryhm[aä]|notre\s+[eé]quipe)\b",
    re.I,
)
_DISCOVERY_TIER2_RE = re.compile(
    r"/(?:about|about-us|company|our-company|our-story|mission|ueber-uns|über-uns|"
    r"om[\s\-]?oss|om[\s\-]?os|meista|a[\s\-]?propos|unternehmen)(?:/|\s|$)|"
    r"\b(?:about(?:\s+us)?|our\s+story|our\s+company|über\s+uns|om\s+oss|om\s+os|meist[aä]|[àa]\s+propos)\b",
    re.I,
)
_DISCOVERY_TIER3_RE = re.compile(
    r"/(?:contact|contact-us|kontakt|kontakta[\s\-]?oss|careers?|jobs?|karriere|karri[aä]r|"
    r"work-with-us|join-us|hiring)(?:/|\s|$)|"
    r"\b(?:contact(?:\s+us)?|kontakt|kontakta\s+oss|careers?|jobs?|karriere|karri[aä]r|join\s+us|work\s+with\s+us)\b",
    re.I,
)

# Require an explicit company-wide statement. Bare staff counts on careers
# pages routinely describe a local office, a department or a customer.
_COUNT = r"([1-9]\d{0,2}(?:,\d{3}){1,2}|[1-9]\d{0,6})(?![\w+]|[.,]\d)"
_HEADCOUNT_PATTERNS = (
    re.compile(r"\bwith\s+" + _COUNT + r"\s+(?:experts|employees|professionals|people) worldwide,? we\b", re.I),
    re.compile(r"\b(?:we (?:employ|have|are)|our (?:company|organi[sz]ation) (?:has|employs)|"
               r"we['’]re|we are (?:a |an )?(?:global team|team|company|workforce|organi[sz]ation) of)"
               r"\s+" + _COUNT + r"\s+(?:employees|people|team members|staff|colleagues)\b", re.I),
    re.compile(r"\b(?:company size|number of employees|company headcount)\s*[:–-]\s*" +
               _COUNT + r"(?!\s*(?:[-–—+]|to\b|or more))", re.I),
    re.compile(r"\b(?:a|an|we are a)\s+" + _COUNT +
               r"[- ](?:person|employee|member)\s+(?:company|startup|firm|organi[sz]ation)\b", re.I),
    re.compile(r"\bwir beschäftigen\s+" + _COUNT + r"\s+mitarbeiter(?:innen)?\b", re.I),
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
_TITLE_PROSE_CLAUSE_RE = re.compile(
    r"(?:^(?:a|an)\s+|"
    r":\s*(?:the\s+role\b|this\s+role\b|you\s+will\b|we\s+are\b|as\s+(?:a|an)\b)|"
    r"\b(?:will|would|shall|should|must|typically|involve[sd]?|"
    r"the\s+following|responsible\s+for)\b)",
    re.I,
)
_ALLOWED_TITLE_ORG_WORDS = {
    "india", "usa", "us", "uk", "vietnam", "asia", "europe", "emea", "apac", "amea",
    "americas", "america", "africa", "finland", "germany", "france", "sweden",
    "singapore", "dubai", "japan", "china", "united", "kingdom", "states", "ireland",
    "australia", "canada", "middle", "east", "west", "north", "south", "pacific",
    "global", "international", "regional", "worldwide", "group", "corporate", "sales",
    "marketing", "product", "products", "engineering", "operations", "ops", "finance",
    "legal", "hr", "human", "resources", "people", "talent", "acquisition", "culture",
    "practices", "sustainability", "esg", "strategy", "strategic", "design", "growth",
    "policy", "technology", "communications", "procurement", "sourcing", "bd",
    "business", "development", "m&a", "grid", "automation", "high", "voltage", "bu",
    "unit", "division", "generics", "biosciences", "places", "services", "electronics",
    "mechanics", "vision", "platform", "environment", "environmental", "power", "clean",
    "energy", "commercial", "supply", "chain", "logistics", "compensation", "rewards",
    "benefits", "governance", "compliance", "cyber", "cybersecurity", "security",
    "risk", "social", "initiatives", "chief", "officer", "financial", "operating",
    "information", "executive", "secretary", "chairman", "chairperson", "treasurer",
    "counsel", "general", "technical", "scientific", "medical", "revenue", "digital",
    "analytics", "insights", "data", "science", "machine", "learning", "ai", "ml",
    "software", "hardware", "cloud", "infrastructure", "devops", "it", "quality",
    "assurance", "manufacturing", "research", "r&d", "customer", "success", "support",
    "experience", "partnerships", "field", "content", "brand", "demand", "generation",
    "public", "relations", "pr", "ehs", "hse", "hseq", "safety", "health", "climate",
    "carbon", "renewable", "renewables", "solar", "wind", "battery", "hydrogen",
    "circular", "economy", "civil", "mechanical", "electrical", "structural",
    "geotechnical", "piping", "markets", "projects", "program", "programs", "programme",
    "regulatory", "affairs", "external", "internal", "creative", "ux", "ui",
    "accounting", "tax", "audit", "payroll", "trading", "diversity", "equity",
    "inclusion", "workplace", "facilities",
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
_HONORIFIC_PREFIX_RE = re.compile(
    r"^(?:(?:prof(?:essor)?|dr|mr|mrs|ms|mx|ing)\.?\s+)+",
    re.I,
)
_EXCLUDED_SECTION_RE = re.compile(
    r"\b(?:(?:our\s+)?investors?|backed\s+by|backing|venture\s+partners?|shareholders?|"
    r"(?:our\s+)?advis(?:or|er)s?|advisory\s+board|board\s+of\s+advis(?:or|er)s?|"
    r"scientific\s+advisory|(?:our\s+)?mentors?|testimonials?|customer\s+stories|"
    r"what\s+our\s+(?:customers?|clients?)\s+say|client\s+stories|reviews?|"
    r"case\s+studies|in\s+the\s+news|press|media\s+coverage|featured\s+in|"
    r"speakers?|panelists?|portfolio(?:\s+companies)?|alumni)\b",
    re.I,
)
_TEAM_SECTION_RE = re.compile(
    r"\b(?:our\s+team|meet\s+the\s+team|leadership|management|founders?|executives?|"
    r"our\s+people|who\s+we\s+are|impressum)\b",
    re.I,
)
_CARD_PERSON_REJECT_RE = re.compile(
    r"\b(?:advisor|advisory|investor|mentor|testimonial|board\s+observer|"
    r"alumni|emeritus|in\s+memoriam|non[\s\-]?executive|independent\s+director|"
    r"customer(?!\s+(?:success|support|service|experience|care|operations|ops|relations|onboarding|acquisition|retention|insights))|"
    r"client(?!\s+(?:success|support|service|services|experience|care|relations|delivery|management|operations|partnerships))|"
    r"speaker|panelist|keynote|venture\s+capitalist|vc)\b",
    re.I,
)
_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header",
    "hr", "li", "main", "nav", "ol", "p", "section", "table", "tbody", "td", "tfoot",
    "th", "thead", "tr", "ul",
})
_DANGLING_TITLE_END_RE = re.compile(r"(?:\bof|\bfor|\band|&|,|/|-|–|—)$", re.I)
_ROLE_PRIORITY = {
    "founder": 4,
    "dept_head": 3,
    "exec": 2,
    "hiring_manager": 2,
    "recruiter": 1,
    "hr": 1,
    "other": 0,
}
_INLINE_DELIM_RE = re.compile(r"\s*[:–—]\s*|\s+-\s+")
_SITE_NAME_CHARS = (
    r"(?:(?:Prof|Dr|Mr|Mrs|Ms)\.?\s+)*"
    r"[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'\-]+"
    r"(?:\s+(?:[A-Z]\.|van|de|von|da|di|der|den|bin|al|la|[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'\-]+)){1,3}"
)
_SITE_ROLE_PHRASE = (
    r"(?:co[\s\-]?founder(?:\s*(?:&|and|/)\s*(?:ceo|cto|coo|cfo|cmo|cpo|md|president|chief\s+\w+\s+officer))?|"
    r"founder(?:\s*(?:&|and|/)\s*(?:ceo|cto|coo|cfo|cmo|cpo|md|president|chief\s+\w+\s+officer))?|"
    r"founding\s+partner|managing\s+director|executive\s+director|"
    r"gesch[aä]ftsf[uü]hrer(?:in)?|mitgr[uü]nder(?:in)?|gr[uü]nder(?:in)?|"
    r"chief\s+executive(?:\s+officer)?|ceo|cto|coo|cfo|cmo|president|"
    r"head\s+of\s+[A-Za-z&/\-]+(?:\s+[A-Za-z&/\-]+){0,3}|"
    r"(?:vp|vice\s+president)(?:\s+of|,)?\s+[A-Za-z&/\-]+(?:\s+[A-Za-z&/\-]+){0,3}|"
    r"director\s+of\s+[A-Za-z&/\-]+(?:\s+[A-Za-z&/\-]+){0,3}|"
    r"[A-Za-z&/\-]+\s+director|"
    r"head\s+of\s+(?:talent|hr|people)|talent\s+acquisition(?:\s+(?:manager|lead))?|hr\s+manager)"
)
_SITE_INLINE_ROLE_NAME_RE = re.compile(
    rf"(?<!\w)(?i:{_SITE_ROLE_PHRASE})\s*(?:[:–—]|\s-\s)\s*({_SITE_NAME_CHARS})(?!\w)",
)
_SITE_NAME_PAREN_ROLE_RE = re.compile(
    rf"^\s*({_SITE_NAME_CHARS})\s*\(\s*(?i:{_SITE_ROLE_PHRASE})\s*\)\s*$",
)
_FOUNDED_BY_RE = re.compile(
    rf"^(?:(?:[Ww]e|[A-Z][A-Za-z0-9&'\-]*(?:\s+[A-Z][A-Za-z0-9&'\-]*){{0,2}})\s+"
    rf"(?:was|were)\s+)?(?i:(?:co[\s\-]?)?founded\s+by)\s+"
    rf"({_SITE_NAME_CHARS}(?:\s*(?:,|\band\b|&)\s*{_SITE_NAME_CHARS}){{0,3}})"
    rf"(?:\s+(?:in\s+(?:19|20)\d{{2}}|to\b|with\b)|[.,;]|$)",
)
_FOUNDED_BY_REJECT_RE = re.compile(
    r"\b(?:acquired|acquisition|subsidiary|partner(?:ed|s)?|investor|invested|client|"
    r"customer|backed|portfolio|former|previously|originally|merged|spun\s+out)\b",
    re.I,
)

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
    if not t or len(t) > 75 or "@" in t or "http://" in t.lower() or "https://" in t.lower():
        return ""
    if t.isdigit():
        return ""
    if t.endswith(".") and not re.search(r"\b(?:inc|ltd|jr|sr)\.$", t, re.I):
        return ""
    if _SENTENCE_TITLE_VERB_RE.search(t) or _TITLE_PROSE_CLAUSE_RE.search(t):
        return ""
    return t


def _clean_person_name(raw_name, brand_tokens=()):
    name = re.sub(r"\s+", " ", str(raw_name or "")).strip(" .,;:|—–-")
    name = _HONORIFIC_PREFIX_RE.sub("", name).strip(" .,;:|—–-")
    if _looks_like_person_name(name, brand_tokens=brand_tokens):
        return name
    return ""


def _merge_person_record(by_name, person):
    name = (person.get("name") or "").strip()
    if not name:
        return
    key = name.lower()
    prev = by_name.get(key)
    if not prev:
        by_name[key] = dict(person)
        return
    if role_category(prev.get("title")) in {"hr", "recruiter"}:
        return
    if role_category(person.get("title")) in {"hr", "recruiter"}:
        by_name[key] = dict(person)
        return
    if not prev.get("email") and person.get("email"):
        prev["email"] = person["email"]
        prev["email_status"] = person.get("email_status", "unverified")
        if person.get("source_url"):
            prev["source_url"] = person["source_url"]
    if not prev.get("linkedin_url") and person.get("linkedin_url"):
        prev["linkedin_url"] = person["linkedin_url"]
    for meta_key in ("source_url", "evidence", "department", "role_kind"):
        if not prev.get(meta_key) and person.get(meta_key):
            prev[meta_key] = person[meta_key]
    prev_title = prev.get("title") or ""
    new_title = person.get("title") or ""
    prev_rank = _ROLE_PRIORITY.get(role_category(prev_title), 0)
    new_rank = _ROLE_PRIORITY.get(role_category(new_title), 0)
    if new_rank > prev_rank or (new_rank == prev_rank and len(new_title) > len(prev_title)):
        prev["title"] = new_title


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
    sitemap=False,
    robot_cache=None,
    deadline=None,
    domain=None,
    status_out=None,
):
    """GET a public http(s) URL with SSRF checks on every redirect hop and bounded byte reads."""
    current = url
    for hop in range(max_redirects + 1):
        if status_out is not None:
            status_out.clear()
            status_out["transient"] = False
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
                rp = _load_robots(
                    origin, session, safe_hosts=safe_hosts, deadline=deadline, domain=domain,
                    blocked_out=robot_cache.get("_blocked_reasons"),
                )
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
                if status_out is not None:
                    status_out["status"] = resp.status_code
                return current, ""
            if resp.status_code != 200:
                if status_out is not None:
                    status_out["status"] = resp.status_code
                    status_out["transient"] = 500 <= resp.status_code < 600
                return None, None
            ctype = ((resp.headers or {}).get("Content-Type") or "").lower()
            if sitemap:
                if "xml" not in ctype and "text/plain" not in ctype:
                    return None, None
            elif allow_plain_text:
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
            if status_out is not None:
                status_out["status"] = 200
            return current, body
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            if status_out is not None:
                status_out["status"] = "timeout" if isinstance(exc, requests.exceptions.Timeout) else "connection_error"
                status_out["transient"] = True
            return None, None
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
    """Store only point counts. Never manufacture an employee count from a band."""
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    match = re.fullmatch(_COUNT, str(raw).strip())
    if match and (value := int(match[1].replace(",", ""))) <= 5_000_000:
        return value
    return None


def _headcounts(text):
    norm = re.sub(r"\s+", " ", text or "")
    counts = set()
    for pat in _HEADCOUNT_PATTERNS:
        for m in pat.finditer(norm):
            before = norm[max(0, m.start()-60):m.start()]
            after = norm[m.end():m.end()+60]
            if _HEADCOUNT_PREV_REJECT_RE.search(before) or _HEADCOUNT_NEXT_REJECT_RE.search(after):
                continue
            if re.search(r"^\s*(?:in (?:our|the) |on (?:our|the) |at our |by 20\d\d|in 20\d\d|or more)", after, re.I):
                continue
            if value := _parse_int_count(m[1]):
                counts.add(value)
    return counts


_SIZE_BAND = re.compile(
    r"\b(?:company size|number of employees|company headcount)\s*[:–-]\s*" +
    _COUNT + r"\s*(?:[-–—]|to)\s*" + _COUNT + r"(?!\s*\+)", re.I)
_SIZE_FLOOR = re.compile(
    r"\b(?:we (?:employ|have)|our company (?:has|employs)|company size:)\s+"
    r"(?:(?:more than|at least|over)\s+([\d,]{1,9})|([\d,]{1,9})\s*\+)"
    r"\s+(?:employees|people|team members|professionals)\b", re.I)


def _size_bands(text):
    norm = re.sub(r"\s+", " ", text or "")
    for pattern in (_SIZE_BAND, _SIZE_FLOOR):
        for m in pattern.finditer(norm):
            if _HEADCOUNT_PREV_REJECT_RE.search(norm[max(0, m.start()-60):m.start()]):
                continue
            if pattern is _SIZE_BAND:
                lo, hi = _parse_int_count(m[1]), _parse_int_count(m[2])
            else:
                lo, hi = _parse_int_count(m[1] or m[2]), 5_000_000
            if lo and hi and lo < hi:
                yield lo, hi


def extract_headcount_from_text(text):
    counts = _headcounts(text)
    return next(iter(counts)) if len(counts) == 1 else None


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


def _pick_jsonld_title(raw_title, default_title=None, company_name="", domain=""):
    items = raw_title if isinstance(raw_title, list) else ([raw_title] if raw_title else [])
    cleaned = []
    for entry in items:
        if not isinstance(entry, str):
            continue
        t = _clean_title(entry)
        if not t or _is_foreign_company_title(t, company_name=company_name, domain=domain):
            continue
        if t.lower() not in {c.lower() for c in cleaned}:
            cleaned.append(t)
    if not cleaned:
        fallback = _clean_title(default_title)
        if fallback and not _is_foreign_company_title(fallback, company_name=company_name, domain=domain):
            return fallback
        return ""
    cleaned.sort(key=lambda t: (_ROLE_PRIORITY.get(role_category(t), 0), len(t)), reverse=True)
    best = cleaned[0]
    if len(cleaned) >= 2 and role_category(best) == "founder":
        second = next((t for t in cleaned[1:] if role_category(t) in {"dept_head", "exec"}), None)
        if second and second.lower() not in best.lower():
            combined = f"{best} & {second}"
            if len(combined) <= 75:
                best = combined
    if default_title == "Founder" and role_category(best) != "founder":
        combined = f"Founder & {best}"
        best = combined if len(combined) <= 75 else "Founder"
    return best


def _is_foreign_works_for(item, domain=""):
    if not domain:
        return False
    wf = item.get("worksFor") or item.get("affiliation")
    if not wf:
        return False
    entries = wf if isinstance(wf, list) else [wf]
    saw_url = False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "").strip()
        if url.startswith(("http://", "https://")):
            saw_url = True
            if _is_same_or_subdomain(company_domain(url), domain):
                return False
    return saw_url


def _resolve_jsonld_ref(item, id_map):
    if not isinstance(item, dict) or not id_map:
        return item
    ref = item.get("@id")
    if not ref or ref not in id_map:
        return item
    target = id_map[ref]
    if target is item or not isinstance(target, dict):
        return item
    merged = dict(target)
    merged.update({k: v for k, v in item.items() if k != "@id"})
    return merged


def _extract_person_from_jsonld(item, default_title=None, company_name="", domain="", id_map=None):
    brand_tokens = _company_brand_tokens(company_name, domain)
    if isinstance(item, str):
        nm = _clean_person_name(item, brand_tokens=brand_tokens)
        cleaned_default = _clean_title(default_title)
        if nm and cleaned_default:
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
    item = _resolve_jsonld_ref(item, id_map)
    if not isinstance(item, dict):
        return None
    if _is_foreign_works_for(item, domain=domain):
        return None
    raw_name = item.get("name") or ""
    if not raw_name and (item.get("givenName") or item.get("familyName")):
        raw_name = f"{item.get('givenName') or ''} {item.get('familyName') or ''}"
    name = _clean_person_name(raw_name, brand_tokens=brand_tokens)
    if not name:
        return None
    title = _pick_jsonld_title(
        item.get("jobTitle"),
        default_title=default_title,
        company_name=company_name,
        domain=domain,
    )
    if not title or role_category(title) == "other":
        return None
    raw_emails = item.get("email")
    email_list = raw_emails if isinstance(raw_emails, list) else ([raw_emails] if raw_emails else [])
    email = ""
    for raw_em in email_list:
        cand_em = _clean_email(raw_em)
        if cand_em and not is_boilerplate_email(cand_em) and (
            not domain or _matches_company_email_domain(cand_em.split("@", 1)[1], domain)
        ):
            email = cand_em
            break
    same_as = item.get("sameAs") or []
    if isinstance(same_as, str):
        same_as = [same_as]
    li_candidates = list(same_as)
    if item.get("url"):
        li_candidates.append(item["url"])
    li = None
    for s in li_candidates:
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


def _extract_card_lines(el):
    parts = []

    def _collect(node):
        if isinstance(node, str):
            txt = str(node)
            if txt:
                parts.append(txt)
            return
        tag = getattr(node, "name", None)
        if not tag:
            return
        if tag == "br":
            parts.append("\n")
            return
        is_block = tag in _BLOCK_TAGS
        if is_block:
            parts.append("\n")
        for child in node.children:
            _collect(child)
        if is_block:
            parts.append("\n")

    _collect(el)
    joined = "".join(parts)
    lines = []
    for raw_ln in joined.splitlines():
        ln = re.sub(r"\s+", " ", raw_ln).strip()
        if ln:
            lines.append(ln)
    return lines


def _is_bio_line(ln):
    return len(ln) > 90 or (ln.endswith(".") and len(ln.split()) > 6)


def _mark_excluded_sections(soup):
    excluded_ids = set()
    for tag in soup.find_all(["blockquote"]):
        excluded_ids.add(id(tag))
        for desc in tag.descendants:
            excluded_ids.add(id(desc))
    for el in soup.find_all(["section", "aside", "div"]):
        if id(el) in excluded_ids:
            continue
        headings = el.find_all(["h1", "h2", "h3", "h4"], limit=4)
        if not headings:
            continue
        head_texts = [re.sub(r"\s+", " ", h.get_text(" ", strip=True)).strip() for h in headings]
        first = head_texts[0]
        if len(first) > 80:
            continue
        if not _EXCLUDED_SECTION_RE.search(first):
            continue
        if any(_TEAM_SECTION_RE.search(ht) for ht in head_texts):
            continue
        # Only mark when the excluded heading belongs directly to this container,
        # not a distant page wrapper that happens to hold the whole site body.
        parent = headings[0].parent
        if parent is el or (parent is not None and parent.parent is el):
            excluded_ids.add(id(el))
            for desc in el.descendants:
                excluded_ids.add(id(desc))
    return excluded_ids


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

    docs = []
    for script in soup.find_all("script"):
        stype = str(script.get("type") or "").lower()
        if "application/ld+json" not in stype:
            continue
        raw_json = script.string or script.get_text() or ""
        if not raw_json.strip():
            continue
        try:
            docs.append(json.loads(raw_json, strict=False))
        except Exception:
            continue

    id_map = {}

    def _index_ids(node, depth=0):
        if depth > 6:
            return
        if isinstance(node, list):
            for el in node:
                _index_ids(el, depth + 1)
            return
        if not isinstance(node, dict):
            return
        nid = node.get("@id")
        if isinstance(nid, str) and nid and node.get("@type"):
            prev = id_map.get(nid)
            if not prev or len(node) > len(prev):
                id_map[nid] = node
        for key in ("@graph", "mainEntity", "itemListElement", "item"):
            if key in node:
                _index_ids(node[key], depth + 1)

    for doc in docs:
        _index_ids(doc)

    counts = set()
    bands = set()
    people_by_name = {}

    def _walk(node, depth=0):
        if depth > 6:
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
            if "numberOfEmployees" in node:
                ne = node["numberOfEmployees"]
                count = None
                if isinstance(ne, dict):
                    if ne.get("value") is not None:
                        count = _parse_int_count(ne.get("value"))
                    elif ne.get("minValue") is not None and ne.get("maxValue") is not None:
                        lo = _parse_int_count(ne.get("minValue"))
                        hi = _parse_int_count(ne.get("maxValue"))
                        if lo and lo == hi:
                            count = lo
                        elif lo and hi and lo < hi:
                            bands.add((lo, hi))
                else:
                    count = _parse_int_count(ne)
                if count:
                    counts.add(count)

            if node.get("email"):
                raw_em = node["email"]
                for em_item in (raw_em if isinstance(raw_em, list) else [raw_em]):
                    _add_email(em_item)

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
                        item,
                        default_title=default_title,
                        company_name=company_name,
                        domain=domain,
                        id_map=id_map,
                    )
                    if person:
                        _merge_person_record(people_by_name, person)

            for key in ("employee", "employees", "member", "members"):
                val = node.get(key)
                if not val:
                    continue
                for item in (val if isinstance(val, list) else [val]):
                    person = _extract_person_from_jsonld(
                        item,
                        company_name=company_name,
                        domain=domain,
                        id_map=id_map,
                    )
                    if person:
                        _merge_person_record(people_by_name, person)

        elif _is_person_type(raw_type):
            person = _extract_person_from_jsonld(
                node, company_name=company_name, domain=domain, id_map=id_map
            )
            if person:
                _merge_person_record(people_by_name, person)
        else:
            for key in ("mainEntity", "itemListElement", "item"):
                if key in node:
                    _walk(node[key], depth + 1)

    for doc in docs:
        _walk(doc)

    out["people"] = list(people_by_name.values())
    out["size_bands"] = sorted(bands)
    out["headcount_claims"] = sorted(counts)
    out["employee_count"] = next(iter(counts)) if len(counts) == 1 else None
    return out


def extract_site_people(html, domain="", company_name="", deadline=None):
    """Extract high-precision founder/exec/recruiter/HR cards from a company webpage."""
    if not html:
        return []
    brand_tokens = _company_brand_tokens(company_name, domain)
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()

    excluded_ids = _mark_excluded_sections(soup)
    by_name = {}

    def _save(person):
        _merge_person_record(by_name, person)

    def _extract_links_and_emails(el):
        in_links = []
        seen_li = set()
        emails = []
        seen_em = set()
        for a in el.find_all("a", href=True):
            href = str(a["href"]).strip()
            if href.startswith("//"):
                href = "https:" + href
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
        return in_links, emails

    # 1. Card-like containers, innermost-first so outer wrappers cannot steal a neighbor's email/LinkedIn.
    ancestor_has_card = set()
    candidates = soup.find_all(["article", "li", "figure", "figcaption", "div", "tr"])
    for el in reversed(candidates):
        if deadline is not None and time.monotonic() >= deadline:
            break
        if id(el) in excluded_ids or id(el) in ancestor_has_card:
            continue
        lines = _extract_card_lines(el)
        if not (1 <= len(lines) <= 12):
            continue
        full_card_text = "\n".join(lines)
        if not (10 <= len(full_card_text) <= 900):
            continue
        if _CARD_FOOTER_REJECT_RE.search(full_card_text):
            continue
        headings = el.find_all(["h2", "h3", "h4"])
        if len(headings) > 2 or (len(headings) == 2 and headings[0].name == headings[1].name):
            continue
        in_links, emails = _extract_links_and_emails(el)
        if len(in_links) > 1 or len(emails) > 1:
            continue

        short_lines = [ln for ln in lines if not _is_bio_line(ln)]
        if not short_lines:
            continue
        if any(
            _CARD_PERSON_REJECT_RE.search(ln)
            for ln in short_lines
            if len(ln) <= 60
        ):
            continue

        title_idx = None
        matched_title = None
        for idx, ln in enumerate(lines):
            if _is_bio_line(ln) or "http" in ln.lower() or "@" in ln:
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
            left_name = _clean_person_name(left, brand_tokens=brand_tokens)
            right_name = _clean_person_name(right, brand_tokens=brand_tokens)
            if left_name and role_category(right) != "other":
                name, raw_title = left_name, right
            elif right_name and role_category(left) != "other":
                name, raw_title = right_name, left

        if not name:
            for h in el.find_all(["h2", "h3", "h4", "h5", "h6", "strong", "b"]):
                cand = _clean_person_name(h.get_text(" ", strip=True), brand_tokens=brand_tokens)
                if cand:
                    name = cand
                    break

        if not name and title_idx is not None and title_idx > 0 and not _is_bio_line(lines[title_idx - 1]):
            cand = _clean_person_name(lines[title_idx - 1], brand_tokens=brand_tokens)
            if cand:
                name = cand

        if not name and title_idx is not None and title_idx + 1 < len(lines) and len(short_lines) <= 4:
            nxt = lines[title_idx + 1]
            if not _is_bio_line(nxt) and role_category(nxt) == "other" and "@" not in nxt and "http" not in nxt.lower():
                cand = _clean_person_name(nxt, brand_tokens=brand_tokens)
                if cand:
                    name = cand

        if not name:
            continue

        # Rejoin split titles (e.g. "Head of" / "Engineering") or dual-role lines ("Co-Founder" / "CTO").
        if title_idx is not None and title_idx + 1 < len(lines):
            nxt = lines[title_idx + 1]
            if (
                not _is_bio_line(nxt)
                and "@" not in nxt
                and "http" not in nxt.lower()
                and not _CARD_PERSON_REJECT_RE.search(nxt)
                and not _EXCLUDED_ROLE_RE.search(nxt)
            ):
                if _DANGLING_TITLE_END_RE.search(raw_title) and len(nxt) <= 45:
                    combined = f"{raw_title} {nxt}"
                    if len(combined) <= 75 and role_category(combined) != "other":
                        raw_title = combined
                elif (
                    not _clean_person_name(nxt, brand_tokens=brand_tokens)
                    and role_category(nxt) != "other"
                    and nxt.lower() not in raw_title.lower()
                ):
                    combined = f"{raw_title} & {nxt}"
                    if len(combined) <= 75 and not _is_foreign_company_title(
                        combined, company_name=company_name, domain=domain
                    ):
                        raw_title = combined

        clean_title = _clean_title(raw_title)
        if not clean_title or _is_foreign_company_title(clean_title, company_name=company_name, domain=domain):
            continue

        if not emails:
            card_deobf = _deobfuscate_line(full_card_text)
            for raw_em in _EMAIL_RE.findall(card_deobf):
                em = _clean_email(raw_em)
                if (
                    em
                    and not is_boilerplate_email(em)
                    and not is_generic_email(em)
                    and _matches_company_email_domain(em.split("@", 1)[1], domain)
                ):
                    if em not in emails:
                        emails.append(em)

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
        for parent in el.parents:
            ancestor_has_card.add(id(parent))

    # 1b. Definition lists (<dl><dt>Role</dt><dd>Name</dd></dl> or reverse).
    for dl in soup.find_all("dl"):
        if deadline is not None and time.monotonic() >= deadline:
            break
        if id(dl) in excluded_ids:
            continue
        items = dl.find_all(["dt", "dd"], recursive=False)
        idx = 0
        while idx + 1 < len(items):
            if items[idx].name != "dt" or items[idx + 1].name != "dd":
                idx += 1
                continue
            dt, dd = items[idx], items[idx + 1]
            idx += 2
            in_links, emails = _extract_links_and_emails(dd)
            t1 = re.sub(r"\s+", " ", dt.get_text(" ", strip=True)).strip()
            t2_parts = []
            for child in dd.children:
                if getattr(child, "name", None) == "a":
                    href = str(child.get("href") or "").strip().lower()
                    if href.startswith("mailto:") or "linkedin.com/in/" in href:
                        continue
                txt = child.get_text(" ", strip=True) if hasattr(child, "get_text") else str(child)
                if txt and txt.strip():
                    t2_parts.append(txt.strip())
            t2 = re.sub(r"\s+", " ", " ".join(t2_parts)).strip()
            if not t2:
                t2 = re.sub(r"\s+", " ", dd.get_text(" ", strip=True)).strip()
            if not t1 or not t2 or len(t1) > 90 or len(t2) > 90:
                continue
            if _CARD_PERSON_REJECT_RE.search(t1) or _CARD_PERSON_REJECT_RE.search(t2):
                continue
            n1 = _clean_person_name(t1, brand_tokens=brand_tokens)
            n2 = _clean_person_name(t2, brand_tokens=brand_tokens)
            if role_category(t1) != "other" and n2:
                name, raw_title = n2, t1
            elif role_category(t2) != "other" and n1:
                name, raw_title = n1, t2
            else:
                continue
            clean_title = _clean_title(raw_title)
            if not clean_title or _is_foreign_company_title(clean_title, company_name=company_name, domain=domain):
                continue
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

    # 2. Inline lines like "Geschäftsführer: Max Mustermann", "Head of Engineering: Priya Nair",
    #    "Priya Nair (Founder & CEO)", and "Founded by Maya Sen and Rohan Kulkarni".
    inline_text_lines = []
    for node in soup.find_all(["p", "li", "dd", "td", "h1", "h2", "h3", "h4", "h5", "div", "footer", "section", "article"]):
        if id(node) in excluded_ids:
            continue
        if node.name in {"div", "footer", "section", "article"} and node.find(["p", "li", "dd", "td", "div", "h1", "h2", "h3", "h4", "h5"]):
            continue
        for ln in _extract_card_lines(node):
            inline_text_lines.append(ln)

    for ln in inline_text_lines:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if len(ln) > 180 or _EXCLUDED_ROLE_RE.search(ln) or _CARD_PERSON_REJECT_RE.search(ln):
            continue
        matched_inline = False
        for pat in (_INLINE_ROLE_NAME_RE, _SITE_INLINE_ROLE_NAME_RE):
            m = pat.search(ln)
            if not m:
                continue
            raw_label, raw_name = _INLINE_DELIM_RE.split(m.group(0), maxsplit=1) if pat is _SITE_INLINE_ROLE_NAME_RE else (
                _INLINE_DELIM_RE.split(m.group(0), maxsplit=1)[0], m.group(1)
            )
            cand_name = _clean_person_name(raw_name, brand_tokens=brand_tokens)
            if not cand_name:
                continue
            label = _clean_title(raw_label)
            if not label or role_category(label) == "other" or _is_foreign_company_title(
                label, company_name=company_name, domain=domain
            ):
                continue
            _save({
                "name": cand_name,
                "title": label,
                "email": None,
                "email_status": "unknown",
                "linkedin_url": None,
                "provider": "site_crawl",
            })
            matched_inline = True
            break
        if matched_inline:
            continue

        if len(ln) <= 95:
            m_paren = _SITE_NAME_PAREN_ROLE_RE.match(ln)
            if m_paren:
                cand_name = _clean_person_name(m_paren.group(1), brand_tokens=brand_tokens)
                raw_role = ln[ln.rfind("(") + 1 : ln.rfind(")")]
                label = _clean_title(raw_role)
                if cand_name and label and role_category(label) != "other" and not _is_foreign_company_title(
                    label, company_name=company_name, domain=domain
                ):
                    _save({
                        "name": cand_name,
                        "title": label,
                        "email": None,
                        "email_status": "unknown",
                        "linkedin_url": None,
                        "provider": "site_crawl",
                    })
                    continue

        if not _FOUNDED_BY_REJECT_RE.search(ln):
            m_fb = _FOUNDED_BY_RE.match(ln)
            if m_fb:
                names_blob = m_fb.group(1)
                for chunk in re.split(r"\s*(?:,|\band\b|&)\s*", names_blob):
                    cand_name = _clean_person_name(chunk, brand_tokens=brand_tokens)
                    if cand_name:
                        _save({
                            "name": cand_name,
                            "title": "Founder",
                            "email": None,
                            "email_status": "unknown",
                            "linkedin_url": None,
                            "provider": "site_crawl",
                        })

    return list(by_name.values())


def _page_terms(value):
    return " ".join(re.findall(r"[^\W_]+", str(value or "").casefold()))


class _CompanyPages:
    """Prioritize evidence for live openings within the existing domain budget."""

    def __init__(self, root, domain, manager_names=(), departments=()):
        self.domain = domain
        self.pending = {}
        self.visited = {root.rstrip("/")}
        self.names = {_page_terms(n) for n in manager_names if _looks_like_person_name(n)}
        self.teams = {_page_terms(d) for d in departments if d and len(d) > 2}
        self.teams.discard("hr")

    def prioritize_profiles(self, people):
        for person in people:
            if person.get("email") or not person.get("name"):
                continue
            title = person.get("title")
            if role_category(title) == "founder" or department_match(title, self.teams):
                self.names.add(_page_terms(person["name"]))

    def offer(self, href, base, anchor="", depth=1, fallback=False):
        if not href or href.startswith("#") or len(href) > 2048:
            return
        try:
            parsed = urlparse(urljoin(base, href))
        except ValueError:
            return
        if not _is_same_or_subdomain(parsed.hostname, self.domain):
            return
        path = parsed.path or "/"
        if path.lower().endswith(_SKIP_LINK_EXTS) or _SKIP_DISCOVERY_PATH_RE.search(path):
            return
        url = urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))
        key = url.rstrip("/")
        if key in self.visited or not is_safe_public_url(url, resolve_dns=False):
            return
        probe = f"{path} {anchor[:120]}"
        words = f" {_page_terms(probe)} "
        if fallback:
            rank = 8
        elif any(f" {name} " in words for name in self.names):
            rank = 0
        elif re.search(r"\b(?:founders?|cofounders?|gründer|fondateurs?)\b", words):
            rank = 1
        elif any(f" {team} " in words for team in self.teams) and re.search(
                r"\b(?:leadership|departments?|teams?|people|directors?|managers?|head|experts|contact)\b", words):
            rank = 2
        elif _DISCOVERY_TIER1_RE.search(probe) or re.search(
                r"\b(?:equipe|équipe|leitung|ledningsgrupp|johtoryhmä|management team)\b", words):
            rank = 3
        elif _DISCOVERY_TIER2_RE.search(probe):
            rank = 4
        elif _DISCOVERY_TIER3_RE.search(probe):
            rank = 6
        else:
            return
        if key not in self.pending or rank < self.pending[key][0]:
            self.pending[key] = (rank, depth, url)

    def links(self, html, base, depth):
        if not html or depth > 3:
            return
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True, limit=1000):
            self.offer(str(a["href"]).strip(), base, a.get_text(" ", strip=True), depth)

    def seed(self, html, root):
        self.links(html, root, 1)
        locale = _LOCALE_PREFIX_RE.match(urlparse(root).path or "")
        for prefix in ([f"/{locale[1]}", ""] if locale else [""]):
            for path in STATIC_SITE_PATHS:
                self.offer(prefix + path, root, fallback=True)

    def pop(self):
        key = min(self.pending, key=lambda k: self.pending[k][:2])
        self.visited.add(key)
        return self.pending.pop(key)


def discover_site_pages(homepage_html, root_url, domain, max_pages=MAX_PAGES_PER_DOMAIN):
    pages = _CompanyPages(root_url, domain)
    pages.seed(homepage_html, root_url)
    return [pages.pop()[2] for _ in range(min(len(pages.pending), max_pages - 1))]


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
    endpoints = (
        ("https://dns.google/resolve", {"Accept": "application/json"}),
        ("https://cloudflare-dns.com/dns-query", {"Accept": "application/dns-json"}),
    )
    last_exc = None
    for endpoint, headers in endpoints:
        try:
            resp = _request_with_retry(
                "get",
                endpoint,
                session=s,
                max_retries=1,
                base_delay=0.3,
                params={"name": domain, "type": "MX"},
                headers=headers,
                timeout=(CONNECT_TIMEOUT, 6),
                stream=isinstance(s, requests.Session),
            )
            if resp.status_code != 200:
                if isinstance(resp, requests.Response):
                    resp.close()
                continue
            data = _read_bounded_json(resp, MAX_DOH_BYTES)
            if not isinstance(data, dict):
                continue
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
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc:
        raise last_exc
    return None, None, []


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


def _load_robots(base_url, session, safe_hosts=None, deadline=None, domain=None, blocked_out=None):
    rp = RobotFileParser()
    robots_url = urljoin(base_url, "/robots.txt")
    meta = {}
    _, body = _safe_get(
        session,
        robots_url,
        timeout=(CONNECT_TIMEOUT, 5),
        max_bytes=MAX_ROBOTS_BYTES,
        safe_hosts=safe_hosts,
        allow_plain_text=True,
        deadline=deadline,
        domain=domain,
        status_out=meta,
    )
    if body is None and meta.get("transient") and (deadline is None or time.monotonic() + 0.5 < deadline):
        _, body = _safe_get(
            session,
            robots_url,
            timeout=(CONNECT_TIMEOUT, 5),
            max_bytes=MAX_ROBOTS_BYTES,
            safe_hosts=safe_hosts,
            allow_plain_text=True,
            deadline=deadline,
            domain=domain,
            status_out=meta,
        )
    if body:
        rp.parse(body.splitlines())
        return rp
    # A missing file is allowed. 401/403/429 and persistent timeouts/5xx defer the crawl.
    if body is None:
        rp.disallow_all = True
        if blocked_out is not None:
            blocked_out.append(str(meta.get("status") or "unreachable"))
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


_AUTH_HC_SOURCES = frozenset({
    "wikidata", "snov", "apollo", "jsonld",
    "sec_edgar", "companies_house", "nordic_registry", "wikipedia",
})
_WEAK_HC_SOURCES = frozenset({
    "site_text", "spa", "company_description", "job_description", "llm_site", "llm_jd",
})


def _same_person_name(a, b):
    def _tokens(val):
        norm = unicodedata.normalize("NFKD", str(val or ""))
        ascii_txt = "".join(ch for ch in norm if not unicodedata.combining(ch)).lower()
        toks = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", ascii_txt)
        if len(toks) >= 2 and toks[0] in {"dr", "prof", "mr", "mrs", "ms", "mx"}:
            toks = toks[1:]
        while len(toks) >= 2 and toks[-1] in {"jr", "sr", "ii", "iii", "iv", "v", "phd", "md", "mba"}:
            toks.pop()
        return toks
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    if len(ta) >= 2 and len(tb) >= 2:
        if ta[0] != tb[0] or ta[-1] != tb[-1]:
            return False
        ma, mb = ta[1:-1], tb[1:-1]
        if ma and mb:
            if len(ma) != len(mb):
                return False
            for x, y in zip(ma, mb):
                if x == y:
                    continue
                if (len(x) == 1 and y.startswith(x)) or (len(y) == 1 and x.startswith(y)):
                    continue
                return False
        return True
    return ta == tb


def _record_headcount_evidence(store, source, *, count=None, lo=None, hi=None, url=None, raw_text=None):
    """Append one bounded, non-empty headcount evidence entry (max 5 per source)."""
    if not source:
        return
    c = _parse_int_count(count) if count is not None else None
    mn = _parse_int_count(lo) if lo is not None else None
    mx = _parse_int_count(hi) if hi is not None else None
    if c is not None and mn == c and mx == c:
        mn = mx = None
    clean_url = str(url).strip() if isinstance(url, str) and url.strip() else None
    clean_text = re.sub(r"\s+", " ", raw_text).strip()[:200] if isinstance(raw_text, str) and raw_text.strip() else None
    if c is None and mn is None and mx is None and clean_url is None and clean_text is None:
        return
    entry = {"count": c, "min": mn, "max": mx, "url": clean_url, "raw_text": clean_text}
    bucket = store.setdefault(source, [])
    if entry not in bucket and len(bucket) < 5:
        bucket.append(entry)


def _wikidata_best_headcount_detail(claims):
    best = None
    for st in _wikidata_entity_claims(claims, "P1128"):
        try:
            dv = st["mainsnak"]["datavalue"]["value"]
            raw_amount = str(dv.get("amount", "")).lstrip("+")
            count = _parse_int_count(raw_amount)
        except Exception:
            continue
        if not count:
            continue
        quals = st.get("qualifiers") or {}
        if quals.get("P582"):
            continue
        pit = max((_wikidata_time_tuple(q) for q in quals.get("P585") or ()), default=(0, 0, 0))
        rank_score = 2 if st.get("rank") == "preferred" else 1
        if pit[0] and not date.today().year - 2 <= pit[0] <= date.today().year:
            continue
        key = (pit, rank_score)
        if best is None or key > best[0]:
            best = (key, count)
    return (best[1], best[0][0][0] or None) if best else (None, None)


def _wikidata_best_headcount(claims):
    return _wikidata_best_headcount_detail(claims)[0]


def _wikidata_stale_headcount_bands(claims):
    """Turn 3-5 yr old large (>=200) P1128 disclosures into a conservative (30, 5_000_000) floor."""
    yr_now = date.today().year
    for st in _wikidata_entity_claims(claims, "P1128"):
        try:
            dv = st["mainsnak"]["datavalue"]["value"]
            count = _parse_int_count(str(dv.get("amount", "")).lstrip("+"))
        except Exception:
            continue
        if not count or count < 200:
            continue
        quals = st.get("qualifiers") or {}
        if quals.get("P582"):
            continue
        pit = max((_wikidata_time_tuple(q) for q in quals.get("P585") or ()), default=(0, 0, 0))
        if pit[0] and yr_now - 5 <= pit[0] < yr_now - 2:
            return [(30, 5_000_000)]
    return []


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
    return out[:25]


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
        emp_count, emp_year = _wikidata_best_headcount_detail(chosen_claims)
        size_bands = [] if emp_count is not None else _wikidata_stale_headcount_bands(chosen_claims)
        wd_hc_evidence = {}
        wd_url = f"https://www.wikidata.org/wiki/{chosen_qid}"
        if emp_count is not None:
            _record_headcount_evidence(
                wd_hc_evidence, "wikidata", count=emp_count, url=wd_url,
                raw_text=f"P1128={emp_count} ({emp_year})" if emp_year else f"P1128={emp_count}",
            )
        elif size_bands:
            lo, hi = size_bands[0]
            _record_headcount_evidence(
                wd_hc_evidence, "wikidata", lo=lo, hi=hi, url=wd_url,
                raw_text=f"stale P1128 floor {lo}+",
            )
        company_li = _wikidata_best_linkedin(chosen_claims)
        ceo_qids = _wikidata_person_qids(chosen_claims, "P169", skip_ended=True)
        # A separate CEO does not rule out living co-founders.
        if emp_count is not None and emp_count >= 30:
            founder_qids = []
        else:
            founder_qids = _wikidata_person_qids(chosen_claims, "P112", skip_ended=True)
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
            "size_bands": size_bands,
            "headcount_evidence": wd_hc_evidence,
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
    *, manager_names=(), departments=(),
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
                "company_linkedin_source": None,
                "person_linkedin_urls": [],
                "people": [],
                "employee_count": None,
                "headcount_source": None,
                "pages_fetched": 0,
                "spa_likely": False,
            }

        parsed = urlparse(base)
        root = f"{parsed.scheme}://{parsed.netloc}"
        robot_cache = {"_blocked_reasons": []}
        spa_likely = False

        emails = []
        seen_emails = set()
        company_lis = []
        seen_company_li = set()
        jsonld_company_lis = []
        company_li_sources = {}
        person_lis = []
        seen_person_li = set()
        people_by_name = {}
        excluded_people = []
        excluded_emails = set()
        sources = {}
        structured_counts = set()
        spa_counts = set()
        structured_bands = set()
        weak_site_bands = set()
        text_counts = set()
        hc_evidence = {}
        pages_fetched = 0
        seen_body_hashes = set()
        home_body_hash = None
        dup_fallback_hits = 0
        spa_build_id = None
        spa_cms_hints = set()
        spa_payload_types = set()
        site_excerpt_parts = []

        def _add_company_li(raw_li, src="site_crawl"):
            li = _clean_linkedin(raw_li)
            if not li or "/company/" not in li:
                return
            if li not in seen_company_li:
                seen_company_li.add(li)
                company_lis.append(li)
            if src == "jsonld":
                if li not in jsonld_company_lis:
                    jsonld_company_lis.append(li)
                company_li_sources[li] = "jsonld"
            else:
                company_li_sources.setdefault(li, src)

        def _merge_spa_result(spa_res, fallback_url=""):
            nonlocal spa_build_id
            if not isinstance(spa_res, dict):
                return
            if not spa_build_id and spa_res.get("build_id"):
                spa_build_id = spa_res["build_id"]
            spa_cms_hints.update(spa_res.get("cms_hints") or ())
            spa_payload_types.update(spa_res.get("payload_types") or ())
            if spa_res.get("company_linkedin_url"):
                _add_company_li(spa_res["company_linkedin_url"], src="spa")
            spa_hc = spa_res.get("headcount_claims") or ()
            spa_counts.update(spa_hc)
            for n in sorted(spa_hc):
                _record_headcount_evidence(hc_evidence, "spa", count=n, url=fallback_url)
            for band in spa_res.get("size_bands") or ():
                if isinstance(band, (list, tuple)) and len(band) == 2:
                    weak_site_bands.add((int(band[0]), int(band[1])))
            spa_sources = spa_res.get("email_sources") or {}
            for em in spa_res.get("emails") or ():
                if em not in seen_emails and _matches_company_email_domain(em.split("@", 1)[1], domain):
                    seen_emails.add(em)
                    emails.append(em)
                    src = spa_sources.get(em) or fallback_url
                    if src:
                        sources.setdefault(em, src)
            for excl in spa_res.get("excluded_people") or ():
                if isinstance(excl, dict):
                    excluded_people.append(excl)
                    em = _clean_email(excl.get("email"))
                    if em:
                        excluded_emails.add(em)
            for person in spa_res.get("people") or ():
                if not isinstance(person, dict):
                    continue
                if role_category(person.get("title")) in {"hr", "recruiter"}:
                    excluded_people.append(person)
                    em = _clean_email(person.get("email"))
                    if em:
                        excluded_emails.add(em)
                    continue
                _merge_person_record(people_by_name, person)
                em = person.get("email")
                if em:
                    src = person.get("source_url") or spa_sources.get(em) or fallback_url
                    if src:
                        sources.setdefault(em, src)

        def _ingest_page(html, page_url=""):
            body_hash = hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()
            if body_hash in seen_body_hashes:
                return False, body_hash
            seen_body_hashes.add(body_hash)

            source = urlparse(page_url)
            public_url = urlunparse((source.scheme, source.netloc, source.path, "", "", ""))
            jld = parse_jsonld_and_meta(html, company_name=company_name, domain=domain)
            structured_counts.update(jld["headcount_claims"])
            for n in jld["headcount_claims"]:
                _record_headcount_evidence(hc_evidence, "jsonld", count=n, url=public_url)
            structured_bands.update(jld["size_bands"])
            for li in jld.get("company_linkedin_urls") or ():
                _add_company_li(li, src="jsonld")
            for em in jld["emails"]:
                if em not in seen_emails and _matches_company_email_domain(em.split("@", 1)[1], domain):
                    seen_emails.add(em)
                    emails.append(em)
            for person in jld["people"]:
                _merge_person_record(people_by_name, person)

            path = (urlparse(page_url).path or "/").rstrip("/") or "/"
            if not _SKIP_DISCOVERY_PATH_RE.search(path) or _DISCOVERY_TIER1_RE.search(path):
                for person in extract_site_people(
                    html, domain=domain, company_name=company_name, deadline=deadline
                ):
                    _merge_person_record(people_by_name, person)

            if _SPA_EXTRACT_MARKER_RE.search(html):
                try:
                    spa_res = extract_spa_data(
                        html, page_url=public_url, domain=domain,
                        company_name=company_name, deadline=deadline,
                    )
                    _merge_spa_result(spa_res, fallback_url=public_url)
                except Exception:
                    pass

            text, mailtos, href_lis = _html_to_text_and_links(html)
            deobf_text = "\n".join(_deobfuscate_line(ln) for ln in text.splitlines() if ln.strip())
            # Only pull site_text headcount from homepage / about / company / careers pages,
            # avoiding prior-employer bios on /people and /leadership.
            if _HEADCOUNT_ALLOWED_PATH_RE.match(path):
                page_text_counts = _headcounts(jld["meta_text"]) | _headcounts(text)
                text_counts.update(page_text_counts)
                for n in sorted(page_text_counts):
                    _record_headcount_evidence(hc_evidence, "site_text", count=n, url=public_url)
                weak_site_bands.update(_size_bands(text))
                weak_site_bands.update(_size_bands(jld["meta_text"]))

            if len(site_excerpt_parts) < 3 and (
                _HEADCOUNT_ALLOWED_PATH_RE.match(path) or _DISCOVERY_TIER1_RE.search(path)
            ):
                compact = re.sub(r"\s+", " ", f"{jld['meta_text']}\n{deobf_text}").strip()
                if len(compact) >= 60:
                    site_excerpt_parts.append(compact[:2500])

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

            # Keep the first page that actually published each address.
            for email in emails:
                sources.setdefault(email, public_url)
            for person in people_by_name.values():
                if person.get("email"):
                    sources.setdefault(person["email"], person.get("source_url") or public_url)
            return True, body_hash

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
            _, home_body_hash = _ingest_page(home_html, home_url or root)

        discovery_root = home_url or root
        pages = _CompanyPages(discovery_root, domain, manager_names, departments)
        pages.prioritize_profiles(people_by_name.values())
        pages.seed(home_html, discovery_root)
        # Spend one speculative URL on a sitemap when navigation is sparse.
        # Support at most 1 level (2 preferred child sitemaps); never parse XML entities.
        attempts = 0
        if home_html and not any(rank <= 3 for rank, _, _ in pages.pending.values()):
            attempts += 1
            _, xml = _safe_get(
                s, urljoin(discovery_root, "/sitemap.xml"), sitemap=True,
                safe_hosts=safe_hosts, robot_cache=robot_cache, deadline=deadline, domain=domain,
            )
            xml_text = xml or ""
            locs = re.findall(r"<loc>\s*([^<\s]{1,2048})\s*</loc>", xml_text, re.I)[:2000]
            if re.search(r"<sitemapindex\b", xml_text, re.I):
                child_candidates = [
                    u for u in locs
                    if _is_same_or_subdomain(urlparse(u).hostname, domain)
                    and is_safe_public_url(u, resolve_dns=False)
                    and not _SITEMAP_CHILD_SKIP_RE.search(urlparse(u).path or "")
                ]
                child_candidates.sort(
                    key=lambda u: (not bool(_SITEMAP_CHILD_PREFER_RE.search(urlparse(u).path or "")), len(u))
                )
                for child_url in child_candidates[:2]:
                    if attempts >= MAX_PAGES_PER_DOMAIN - 2:
                        break
                    attempts += 1
                    _, child_xml = _safe_get(
                        s, child_url, sitemap=True,
                        safe_hosts=safe_hosts, robot_cache=robot_cache, deadline=deadline, domain=domain,
                    )
                    for loc in re.findall(r"<loc>\s*([^<\s]{1,2048})\s*</loc>", child_xml or "", re.I)[:2000]:
                        pages.offer(loc, discovery_root)
            else:
                for loc in locs:
                    pages.offer(loc, discovery_root)
        while pages.pending and attempts < MAX_PAGES_PER_DOMAIN - 1:
            attempts += 1
            rank, depth, target = pages.pop()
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
            resolved = final_url or target
            if resolved.rstrip("/") != target.rstrip("/") and resolved.rstrip("/") in pages.visited:
                continue
            if _SKIP_DISCOVERY_PATH_RE.search(urlparse(resolved).path) and not _DISCOVERY_TIER1_RE.search(urlparse(resolved).path):
                continue
            pages.visited.add(resolved.rstrip("/"))
            pages.pending.pop(resolved.rstrip("/"), None)
            pages_fetched += 1
            is_new, body_hash = _ingest_page(page_html, resolved)
            if not is_new:
                if body_hash == home_body_hash and rank >= 6:
                    dup_fallback_hits += 1
                    if dup_fallback_hits >= 2:
                        break
                continue
            if attempts < MAX_PAGES_PER_DOMAIN - 1:
                pages.prioritize_profiles(people_by_name.values())
                pages.links(page_html, resolved, depth + 1)

        has_personal_email = any(
            p.get("email") and not is_generic_email(p["email"]) for p in people_by_name.values()
        )
        if (spa_build_id or any("wordpress" in h or "next" in h for h in spa_cms_hints)) and (not has_personal_email or spa_likely):
            def _robots_safe_url(u):
                if not is_safe_public_url(u, resolve_dns=True, cache=safe_hosts):
                    return False
                p_u = urlparse(u)
                origin_u = f"{p_u.scheme}://{p_u.netloc}".lower()
                rp = robot_cache.get(origin_u)
                if rp is None:
                    rp = _load_robots(origin_u, s, safe_hosts=safe_hosts, deadline=deadline, domain=domain)
                    robot_cache[origin_u] = rp
                return rp.can_fetch(USER_AGENT, u)

            try:
                cms_res = probe_spa_cms(
                    discovery_root,
                    domain=domain,
                    company_name=company_name,
                    build_id=spa_build_id,
                    cms_hints=sorted(spa_cms_hints),
                    session=s,
                    is_safe_url=_robots_safe_url,
                    max_requests=3,
                    deadline=deadline,
                )
                _merge_spa_result(cms_res, fallback_url=discovery_root)
            except Exception:
                pass

        company_li = _pick_best_company_linkedin(
            jsonld_company_lis or company_lis, company_name=company_name, domain=domain
        )
        company_li_source = company_li_sources.get(company_li) if company_li else None

        # Prefer domain emails and recruiting inboxes ahead of generic info/contact emails.
        emails.sort(
            key=lambda e: (
                _is_same_or_subdomain(e.split("@", 1)[1], domain),
                not is_generic_email(e),
                e.split("@", 1)[0] in _RECRUITING_GENERIC_LOCALS,
            ),
            reverse=True,
        )

        counts = structured_counts | spa_counts | text_counts
        emp_count = next(iter(counts)) if len(counts) == 1 else None
        hc_source = (
            ("jsonld" if structured_counts else ("spa" if spa_counts else "site_text"))
            if emp_count else None
        )

        return {
            "emails": emails,
            "email_sources": sources,
            "company_linkedin_url": company_li,
            "company_linkedin_source": company_li_source,
            "person_linkedin_urls": person_lis[:8],
            "people": list(people_by_name.values()),
            "excluded_people": excluded_people,
            "excluded_emails": sorted(excluded_emails),
            "headcount_claims": sorted(counts),
            "structured_counts": sorted(structured_counts),
            "spa_counts": sorted(spa_counts),
            "text_counts": sorted(text_counts),
            "headcount_evidence": hc_evidence,
            "size_bands": sorted(structured_bands | weak_site_bands),
            "structured_size_bands": sorted(structured_bands),
            "weak_site_bands": sorted(weak_site_bands),
            "employee_count": emp_count,
            "headcount_source": hc_source,
            "pages_fetched": pages_fetched,
            "robots_blocked": list(dict.fromkeys(robot_cache.get("_blocked_reasons") or ())),
            "spa_likely": spa_likely,
            "cms_hints": sorted(spa_cms_hints),
            "spa_payload_types": sorted(spa_payload_types),
            "site_text_sample": "\n\n".join(site_excerpt_parts)[:8000],
        }
    finally:
        if owns_session:
            s.close()


def _is_error_status(status):
    s = str(status or "")
    return (
        s.startswith(("http_", "circuit_open_", "oauth_"))
        or s in {"error", "timeout", "ledger_error", "not_logged_in"}
        or "_error_" in s
    )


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
        self.external_remaining = {}
        self.last_status = {}
        self.run_spend = defaultdict(float)
        self.run_spend_detail = defaultdict(float)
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

    def cap_remaining(self, provider, available):
        self.external_remaining[provider] = max(0.0, float(available))

    def remaining(self, provider):
        local_rem = max(0.0, self.limits.get(provider, 0.0) - self.used.get(provider, 0.0))
        if provider in self.external_remaining:
            return min(local_rem, max(0.0, self.external_remaining[provider]))
        return local_rem

    def can_spend(self, provider, cost=1.0):
        return self.available and 0 < cost <= self.remaining(provider)

    def spend(self, provider, cost=1.0, status="reserved", endpoint=None):
        """Reserve the worst-case charge before a single billable request.

        A lost response may have been charged. Never retry the reservation or
        the paid request, and never reset a shared counter to a local snapshot.
        """
        month = self._sync_month()
        if not self.can_spend(provider, cost):
            if self.available and not _is_error_status(self.last_status.get(provider)):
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
                    if not _is_error_status(self.last_status.get(provider)):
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
        if provider in self.external_remaining:
            self.external_remaining[provider] = max(0.0, self.external_remaining[provider] - cost)
        self.run_spend[provider] += cost
        if endpoint:
            self.run_spend_detail[f"{provider}:{endpoint}"] += cost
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

    def __init__(self, api_key, tracker, session=None, max_org_enrich=None, max_credits_per_run=None):
        self.api_key = (api_key or "").strip()
        self.tracker = tracker
        self.session = session or requests.Session()
        self.disabled = not bool(self.api_key)
        self._health_checked = False
        self._last_call_ok = False
        self.last_call_attempted = False
        self.last_call_depts = []
        self.last_call_managers = []
        raw_cap = (
            os.getenv("APOLLO_MAX_ORG_ENRICH", str(DEFAULT_APOLLO_MAX_ORG_ENRICH))
            if max_org_enrich is None else max_org_enrich
        )
        cap = int(raw_cap if raw_cap not in ("", None) else DEFAULT_APOLLO_MAX_ORG_ENRICH)
        if cap < 0:
            raise ValueError("max_org_enrich must be >= 0")
        self.max_org_enrich = cap
        raw_run_cap = (
            os.getenv("APOLLO_MAX_CREDITS_PER_RUN", str(DEFAULT_APOLLO_MAX_CREDITS_PER_RUN))
            if max_credits_per_run is None else max_credits_per_run
        )
        run_cap = int(raw_run_cap if raw_run_cap not in ("", None) else DEFAULT_APOLLO_MAX_CREDITS_PER_RUN)
        if run_cap < 0:
            raise ValueError("max_credits_per_run must be >= 0")
        self.max_credits_per_run = run_cap
        self._credits_spent = 0.0
        self._org_enrich_calls = 0
        self._org_enrich_target = 0
        self.outcomes = Counter()
        self.unbilled_or_failed_calls = 0
        self._consecutive_match_failures = 0
        self.match_circuit_open = False

    def _run_remaining(self):
        return max(0.0, self.max_credits_per_run - self._credits_spent)

    def _remaining(self):
        return min(self.tracker.remaining(self.name), self._run_remaining())

    def set_org_enrich_reserve(self, count):
        self._org_enrich_target = max(0, min(self.max_org_enrich, int(count or 0)))

    def _can_spend_match(self):
        if self.disabled or self.match_circuit_open:
            return False
        org_left = max(0, self._org_enrich_target - self._org_enrich_calls)
        return self.tracker.can_spend(self.name, 1.0) and self._remaining() >= org_left + 1.0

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
        if self.disabled or (stage == "match" and self.match_circuit_open):
            return {}
        if paid and endpoint == "people/match" and not self._can_spend_match():
            if not _is_error_status(self.tracker.last_status.get(self.name)):
                if self._run_remaining() < 1.0:
                    self.tracker.record_status(self.name, "run_budget_exhausted")
                elif self.tracker.can_spend(self.name, 1.0):
                    self.tracker.record_status(self.name, "org_reserve_active")
                elif self.tracker.available:
                    self.tracker.record_status(self.name, "budget_exhausted")
            return {}
        if paid and self._run_remaining() < 1.0:
            if not _is_error_status(self.tracker.last_status.get(self.name)):
                self.tracker.record_status(self.name, "run_budget_exhausted")
            return {}
        if paid and not self.tracker.spend(self.name, endpoint=endpoint):
            return {}
        if paid:
            self._credits_spent += 1.0
        get = endpoint == "organizations/enrich"
        if get:
            self._org_enrich_calls += 1
        try:
            response = _request_with_retry(
                "get" if get else "post", f"{self.BASE}/{endpoint}",
                session=self.session, headers=self._headers(), timeout=15,
                max_retries=0 if paid else 2, allow_redirects=False,
                **({"params": payload} if get else {"json": payload}),
            )
            if response.status_code == 429 and paid:
                # 429 is rejected before processing; retry once without double-charging credits.
                delay = min(_retry_after_seconds(response, 1.5), 5.0)
                _close_response(response)
                time.sleep(delay)
                response = _request_with_retry(
                    "get" if get else "post", f"{self.BASE}/{endpoint}",
                    session=self.session, headers=self._headers(), timeout=15,
                    max_retries=0, allow_redirects=False,
                    **({"params": payload} if get else {"json": payload}),
                )
            if paid and (response.status_code == 200 or (response.status_code == 404 and stage == "org")):
                self.last_call_attempted = True
            if response.status_code != 200:
                self.outcomes[f"http_{response.status_code}"] += 1
                if paid:
                    self.unbilled_or_failed_calls += 1
                if response.status_code in {401, 402, 403, 429}:
                    self.disabled = True
                if stage == "match":
                    self._consecutive_match_failures += 1
                    if self._consecutive_match_failures >= 5:
                        self.match_circuit_open = True
                        self.tracker.record_status(self.name, f"circuit_open_{response.status_code}_{stage}")
                        print(
                            f"::warning::Apollo people/match circuit opened after "
                            f"{self._consecutive_match_failures} consecutive failures (last=http_{response.status_code})"
                        )
                        return {}
                self.tracker.record_status(self.name, f"http_{response.status_code}_{stage}")
                return {}
            result = response.json()
            self._last_call_ok = True
            if stage == "match":
                self._consecutive_match_failures = 0
            else:
                self.outcomes[f"200_{stage}"] += 1
            self.tracker.record_status(self.name, "ok")
            return result if isinstance(result, dict) else {}
        except (requests.RequestException, ValueError) as exc:
            err_key = "timeout" if isinstance(exc, requests.Timeout) else "error"
            self.outcomes[err_key] += 1
            if paid:
                self.unbilled_or_failed_calls += 1
            if stage == "match":
                self._consecutive_match_failures += 1
                if self._consecutive_match_failures >= 5:
                    self.match_circuit_open = True
                    self.tracker.record_status(self.name, f"circuit_open_{err_key}_{stage}")
                    print(
                        f"::warning::Apollo people/match circuit opened after "
                        f"{self._consecutive_match_failures} consecutive failures (last={err_key})"
                    )
                    return {}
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
        if not self._last_call_ok:
            return None
        person = data.get("person") or {}
        if data.get("match_confidence") in {"none", "low"}:
            self.outcomes["200_low_conf"] += 1
            return None
        if not person:
            self.outcomes["200_no_email"] += 1
            return None
        if person_id and person.get("id") and person["id"] != person_id:
            self.outcomes["200_low_conf"] += 1
            return None
        if name and not _same_person_name(person.get("name"), name):
            self.outcomes["200_low_conf"] += 1
            return None
        cand = self._candidate(person, domain)
        self.outcomes["200_email" if cand else "200_no_email"] += 1
        return cand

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
               lookup_company=None, is_fuzzy=False, bounds=None):
        """Use known supervisors first, then at most two role-filtered reveals per domain."""
        self.last_call_attempted = False
        self.last_call_depts = []
        self.last_call_managers = []
        if not self.tracker.can_spend(self.name):
            if not _is_error_status(self.tracker.last_status.get(self.name)):
                self.tracker.record_status(self.name, "budget_exhausted")
            return None, None, []
        if self._run_remaining() < 1.0:
            if not _is_error_status(self.tracker.last_status.get(self.name)):
                self.tracker.record_status(self.name, "run_budget_exhausted")
            return None, None, []
        if not self.check_health():
            return None, None, []
        employee_count = company_li = None
        if lookup_company or (lookup_company is None and target_role == "unknown"):
            if self._org_enrich_calls < self.max_org_enrich:
                org = self._call("organizations/enrich", {"domain": domain}, "org").get("organization") or {}
                if not org.get("primary_domain") or _host_without_www(org["primary_domain"]) == domain:
                    employee_count = _parse_int_count(org.get("estimated_num_employees"))
                    company_li = org.get("linkedin_url")
            else:
                self.tracker.record_status(self.name, "org_enrich_capped")
        if employee_count and bounds and not bounds["employee_min"] <= employee_count <= bounds["employee_max"]:
            return employee_count, company_li, []
        role = classify_size(employee_count)[1] if employee_count else target_role
        if role == "unknown" or not self._can_spend_match():
            return employee_count, company_li, []

        results = []
        attempts = 0
        if role == "hiring_manager":
            for name in manager_names[:2]:
                if not self._can_spend_match():
                    break
                attempts += 1
                person = self._reveal(domain, name=name)
                if self._last_call_ok:
                    self.last_call_attempted = True
                    self.last_call_managers.append(name)
                if person and role_category(person.get("title")) not in {"recruiter", "hr"}:
                    results.append(person)
        if attempts >= 2 or results or not self._can_spend_match():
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
        any_reveal_ok = False
        for person in sorted(candidates, key=lambda p: provider_rank(p, departments, reporting_titles)):
            functions = {d for d in departments if department_match(person.get("title"), [d])}
            if results and (role == "founder" or not functions - covered):
                continue
            match = self._candidate(person, domain)
            if not match:
                if attempts >= 2:
                    break
                if not self._can_spend_match():
                    reveal_failed = True
                    break
                if not person.get("id"):
                    continue
                attempts += 1
                match = self._reveal(domain, person_id=person["id"])
                if self._last_call_ok:
                    any_reveal_ok = True
                else:
                    reveal_failed = True
            if match and matches_target(match.get("title"), role, departments):
                results.append(match)
                covered.update(functions)
        if (search_ok and not reveal_failed) or any_reveal_ok:
            self.last_call_attempted = True
            if role == "hiring_manager":
                self.last_call_depts = list(departments)
        return employee_count, company_li, results


class HunterProvider:
    name = "hunter"
    BASE = "https://api.hunter.io/v2"

    def __init__(
        self,
        api_key,
        tracker,
        session=None,
        *,
        min_interval_sec=DEFAULT_HUNTER_MIN_INTERVAL_SEC,
        max_429_retries=DEFAULT_HUNTER_MAX_429_RETRIES,
    ):
        self.api_key = (api_key or "").strip()
        self.tracker = tracker
        self.session = session or requests.Session()
        self.disabled = not bool(self.api_key)
        self._last_call_ok = False
        self.last_call_attempted = False
        self.last_call_depts = []
        self.last_call_managers = []
        self.errors = Counter()
        self.account_info = {}
        self._account_synced = False
        self._split_remaining = None
        self._min_interval_sec = max(0.0, float(min_interval_sec or 0.0))
        self._max_429_retries = max(0, int(max_429_retries or 0))
        self._consecutive_429 = 0
        self._last_request_at = 0.0

    def sync_account(self):
        """Sync real remaining credits and reset_date via free GET /v2/account once per run."""
        if self.disabled or self._account_synced:
            return self.account_info
        self._account_synced = True
        try:
            resp = self.session.get(
                f"{self.BASE}/account", headers={"X-API-KEY": self.api_key},
                timeout=10, allow_redirects=False,
            )
            if resp.status_code != 200:
                self.account_info = {"ok": False, "status": f"http_{resp.status_code}"}
                return self.account_info
            data = (resp.json() or {}).get("data")
            if not isinstance(data, dict):
                self.account_info = {"ok": False, "status": "invalid_response"}
                return self.account_info
            reset_date = data.get("reset_date")
            reqs = data.get("requests") if isinstance(data.get("requests"), dict) else {}
            info = {"ok": True, "status": "ok", "reset_date": reset_date}
            def _rem(block):
                if not isinstance(block, dict) or block.get("available") is None:
                    return None
                return max(0.0, float(block["available"]) - float(block.get("used") or 0))
            if (rem := _rem(reqs.get("credits"))) is not None:
                info["remaining"] = round(rem, 2)
                info["source"] = "requests.credits"
                self.tracker.cap_remaining(self.name, rem)
            elif (rem := _rem(data.get("calls"))) is not None:
                info["remaining"] = round(rem, 2)
                info["source"] = "calls"
                self.tracker.cap_remaining(self.name, rem)
            else:
                s_rem = _rem(reqs.get("searches"))
                v_rem = _rem(reqs.get("verifications"))
                if s_rem is not None or v_rem is not None:
                    info["source"] = "requests.split"
                    self._split_remaining = {}
                    if s_rem is not None:
                        info["searches_remaining"] = round(s_rem, 2)
                        info["remaining"] = round(s_rem, 2)
                        self._split_remaining["domain-search"] = s_rem
                    if v_rem is not None:
                        info["verifications_remaining"] = round(v_rem, 2)
                        self._split_remaining["email-verifier"] = v_rem
                    if v_rem is None and s_rem is not None:
                        self.tracker.cap_remaining(self.name, s_rem)
            self.account_info = info
            return info
        except (requests.RequestException, ValueError, TypeError) as exc:
            self.account_info = {"ok": False, "status": f"error_{type(exc).__name__}"}
            return self.account_info

    def _lookup(self, endpoint, cost, params):
        self._last_call_ok = False
        if self.disabled:
            return {}
        if self._split_remaining is not None and endpoint in self._split_remaining and self._split_remaining[endpoint] < cost:
            if not _is_error_status(self.tracker.last_status.get(self.name)):
                self.tracker.record_status(self.name, "budget_exhausted")
            return {}
        if not self.tracker.spend(self.name, cost, endpoint=endpoint):
            return {}
        try:
            resp = None
            for retry_idx in range(self._max_429_retries + 1):
                if self._min_interval_sec > 0 and self._last_request_at > 0:
                    wait = self._min_interval_sec - (time.monotonic() - self._last_request_at)
                    if wait > 0:
                        time.sleep(wait)
                resp = self.session.get(
                    f"{self.BASE}/{endpoint}", params=params, headers={"X-API-KEY": self.api_key},
                    timeout=15, allow_redirects=False,
                )
                self._last_request_at = time.monotonic()
                if resp.status_code != 429 or retry_idx >= self._max_429_retries:
                    break
                delay = _retry_after_seconds(resp, min(1.5 * (2 ** retry_idx), 10.0))
                _close_response(resp)
                time.sleep(delay)
            if resp.status_code != 200:
                self.errors[f"http_{resp.status_code}"] += 1
                if resp.status_code == 429:
                    self._consecutive_429 += 1
                    if self._consecutive_429 >= 3:
                        self.disabled = True
                else:
                    self._consecutive_429 = 0
                    if resp.status_code in {401, 402, 403}:
                        self.disabled = True
                self.tracker.record_status(self.name, f"http_{resp.status_code}_{endpoint}")
                return {}
            self._consecutive_429 = 0
            data = (resp.json() or {}).get("data") or {}
            self._last_call_ok = True
            if self._split_remaining is not None and endpoint in self._split_remaining:
                self._split_remaining[endpoint] = max(0.0, self._split_remaining[endpoint] - cost)
            self.tracker.record_status(self.name, "ok" if data else "ok_empty")
            return data
        except (requests.RequestException, ValueError) as exc:
            self.errors["timeout" if isinstance(exc, requests.Timeout) else "error"] += 1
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
        self.errors = Counter()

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
        if not self.tracker.spend(self.name, endpoint=f"domain-search{resource}"):
            return {}
        self.last_call_attempted = True
        headers = {"Authorization": f"Bearer {self._token}"}
        base = f"{self.BASE}/v2/domain-search{resource}"
        suffix = f"/{prospect_id}" if prospect_id else ""
        try:
            response = self.session.post(
                f"{base}/start{suffix}", headers=headers, params=params,
                timeout=15, allow_redirects=False,
            )
            if response.status_code == 429:
                delay = min(_retry_after_seconds(response, 1.5), 5.0)
                _close_response(response)
                time.sleep(delay)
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
            self.errors["timeout" if isinstance(exc, requests.Timeout) else "error"] += 1
            self.tracker.record_status(self.name, f"error_{type(exc).__name__}")
        return {}

    def _error(self, code, stage):
        self.errors[f"http_{code}"] += 1
        if code in {401, 402, 403, 429}:
            self.disabled = True
        self.tracker.record_status(self.name, f"http_{code}_{stage}")

    def enrich(self, domain, target_role="unknown", *, departments=(), reporting_titles=(), bounds=None):
        self.last_call_attempted = False
        self.last_call_depts = []
        self.last_call_managers = []
        if self.disabled or not self.tracker.can_spend(self.name) or not self._get_token():
            return None, []
        count = None
        if target_role == "unknown":
            info = self._task("", {"domain": domain})
            count = _parse_int_count(info.get("size") or info.get("company_size") or info.get("employees"))
            if count and bounds and not bounds["employee_min"] <= count <= bounds["employee_max"]:
                return count, []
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

    for name, var, url, header in (
        ("getprospect", "GETPROSPECT_API_KEY", "https://api.getprospect.com/v2/credits", "x-api-key"),
        ("tinyfish", "TINYFISH_API_KEY", "https://agent.tinyfish.ai/v1/wallet", "X-API-Key"),
        ("tavily", "TAVILY_API_KEY", "https://api.tavily.com/usage", "Authorization"),
        ("groq", "API_KEY1", "https://api.groq.com/openai/v1/models", "Authorization"),
        ("enrow", "ENROW_API_KEY", "https://api.enrow.io/account/info", "x-api-key"),
        ("gemini", "GEMINI_API_KEY", "https://generativelanguage.googleapis.com/v1beta/models", "x-goog-api-key"),
    ):
        key = (os.getenv(var) or "").strip()
        if not key:
            continue
        try:
            value = "Bearer " + key if header == "Authorization" else key
            resp = s.get(url, headers={header: value}, timeout=12, allow_redirects=False)
            ok = resp.status_code == 200 and isinstance(resp.json(), dict)
            results[name] = {"configured": True, "ok": ok, "status": "ok" if ok else f"http_{resp.status_code}"}
        except Exception as exc:
            results[name] = {"configured": True, "ok": False, "status": type(exc).__name__}

    for name, var in (
        ("exa", "EXA_API_KEY"),
        ("bright_data", "BRIGHT_DATA_API_KEY"),
        ("firecrawl", "FIRECRAWL_API_KEY"),
    ):
        if (os.getenv(var) or "").strip():
            results[name] = {"configured": True, "ok": None, "status": "configured_no_free_check"}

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
            receipt = retry_call(lambda b=batch: db.rpc("save_job_contacts", {"p_rows": b}).execute()).data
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
        for i in range(0, len(unique_ids), 400):
            chunk = unique_ids[i : i + 400]
            rows = retry_call(lambda t=table, c=chunk: db.table(t).select("id,original_description")
                              .in_("id", c).execute()).data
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
    refresh_site_search=False,
):
    if apollo_enabled is None:
        apollo_enabled = paid_enabled
    if existing and existing.get("manual_override"):
        return False
    if only_missing_headcount or only_missing_contacts:
        if not existing:
            return True
        needs_hc = company_size(existing)[1] == "unknown"
        needs_contact = (
            (not _cached_coverage(info) if info else not existing.get("primary_email"))
            and not existing.get("primary_linkedin_url")
        )
        if only_missing_headcount and only_missing_contacts:
            return needs_hc or needs_contact
        if only_missing_headcount:
            return needs_hc
        return needs_contact
    if info and existing:
        prior = existing.get("discovery")
        if refresh_site_search and not (prior or {}).get("site_search_version"):
            return True
        for source in ("company_description", "job_description"):
            counts = info.get(source, set())
            previous = (prior or {}).get("headcount_claims", {}).get(source, [])
            if sorted(counts) != previous:
                return True
        if sorted(info.get("listing_bands", ())) != [tuple(b) for b in (prior or {}).get("listing_bands", [])]:
            return True
        if existing.get("headcount_source") == "conflict" and _is_recent_iso(
            (prior or {}).get("conflict_checked_at"), CONFLICT_COOLDOWN_DAYS, now
        ):
            return False
        if prior is not None and not _cached_coverage(info):
            if prior.get("version") != 3:
                return True
            if paid_enabled:
                # Domains enriched only in --skip-paid mode become eligible once paid is enabled.
                if not prior.get("paid_attempted_at"):
                    return True
                if company_size(existing)[1] == "hiring_manager":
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


def _is_new_priority_domain(info):
    return bool(info.get("has_new_job"))


def _domain_priority_key(item):
    """Prioritize today's new jobs first, then named JD -> <30 -> 30-300 -> >300 -> unknown."""
    dom, info = item
    existing = info.get("existing") or {}
    bucket = company_size(existing)[0]
    tier = (
        0 if info.get("manager_names") else
        1 if bucket == "startup_lt30" else
        2 if bucket == "mid_30_300" else
        3 if bucket == "enterprise_gt300" else
        4
    )
    return (0 if _is_new_priority_domain(info) else 1, tier, -info.get("uncovered", 0), -info["jobs_30d"], dom)


def write_summary(summary, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, sort_keys=True, ensure_ascii=False)


_JOB_COUNTRY_WORK_MODE_RE = re.compile(
    r"\s*(?:[-–—]\s*(?:hybrid|remote|onsite|on[- ]site|wfh)|\((?:hybrid|remote|onsite|on[- ]site|wfh)\))\s*$",
    re.I,
)
_US_ONLY_STATE_CODES = frozenset({
    "AL", "AK", "AZ", "AR", "CT", "DC", "FL", "GA", "HI", "IA", "IL", "KS", "KY",
    "LA", "MA", "MD", "MI", "MN", "MO", "MS", "MT", "NC", "ND", "NE", "NH", "NJ",
    "NM", "NV", "NY", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT",
    "VA", "VT", "WA", "WI", "WV", "WY",
})
_US_AMBIGUOUS_STATE_CODES = frozenset({"CA", "CO", "DE", "ID", "IN", "ME"})
_US_COUNTRY_TOKENS = frozenset({"us", "usa", "u.s.", "u.s.a.", "united states", "united states of america"})


def _extract_job_countries(info):
    """Best-effort country hints from live job locations (zero network)."""
    countries = []
    seen = set()
    for job, _ in info.get("openings") or ():
        loc = str(job.get("location") or "").strip()
        if not loc:
            continue
        parts = []
        for raw_p in re.split(r"[,;/|]+", loc):
            p = _JOB_COUNTRY_WORK_MODE_RE.sub("", raw_p).strip(" -–—")
            if p and p.lower() not in {"remote", "hybrid", "onsite", "on-site", "wfh", "global", "worldwide"}:
                parts.append(p)
        if not parts:
            continue
        tail = parts[-1]
        tail_up = tail.upper()
        if (
            tail.lower() in _US_COUNTRY_TOKENS
            or tail_up in _US_ONLY_STATE_CODES
            or (
                tail_up in _US_AMBIGUOUS_STATE_CODES
                and any(p.lower() in _US_COUNTRY_TOKENS for p in parts)
            )
        ):
            tail = "United States"
        if 2 <= len(tail) <= 40:
            key = tail.casefold()
            if key not in seen:
                seen.add(key)
                countries.append(tail)
    return tuple(countries)


def _is_domain_headcount_resolved(info, site_info, wikidata_info):
    old = info.get("existing") or {}
    if old.get("manual_override"):
        return True
    if _parse_int_count(old.get("employee_count")) and old.get("headcount_source") in _AUTH_HC_SOURCES:
        return True
    # Only authoritative claims/bands suppress free external registries; prose counts never do.
    has_split = any(k in site_info for k in ("structured_counts", "spa_counts", "text_counts"))
    site_auth_counts = (
        site_info.get("structured_counts") or ()
        if has_split
        else (
            () if site_info.get("headcount_source") in _WEAK_HC_SOURCES
            else (site_info.get("headcount_claims") or [site_info.get("employee_count")])
        )
    )
    claims = {
        n for v in (*site_auth_counts, wikidata_info.get("employee_count"))
        if (n := _parse_int_count(v))
    }
    bands = [
        *(site_info.get("structured_size_bands") or ()),
        *(wikidata_info.get("size_bands") or ()),
    ]
    if not has_split and not site_info.get("structured_size_bands") and site_info.get("headcount_source") not in _WEAK_HC_SOURCES:
        bands.extend(site_info.get("size_bands") or ())
    if claims and bands:
        lo, hi = max(b[0] for b in bands), min(b[1] for b in bands)
        return lo <= hi and (max(max(claims), hi) < 30 or min(min(claims), lo) >= 30)
    if claims:
        return max(claims) < 30 or min(claims) >= 30
    if bands:
        lo, hi = max(b[0] for b in bands), min(b[1] for b in bands)
        return lo <= hi and hi < 5_000_000 and (hi < 30 or lo >= 30)
    return False


def _provisional_headcount(info, site_info, wikidata_info, free_hc_info):
    old = info.get("existing") or {}
    claims = set()
    for v in (site_info.get("headcount_claims") or [site_info.get("employee_count")]):
        if n := _parse_int_count(v):
            claims.add(n)
    if n := _parse_int_count(wikidata_info.get("employee_count")):
        claims.add(n)
    for src in ("company_description", "job_description"):
        claims.update(n for v in info.get(src, ()) if (n := _parse_int_count(v)))
    for c in (free_hc_info or {}).get("claims") or ():
        if c.get("status") == "ok" and (n := _parse_int_count(c.get("count"))):
            claims.add(n)
    if not claims and (n := _parse_int_count(old.get("employee_count"))):
        claims.add(n)
    if len(claims) == 1:
        val = next(iter(claims))
        return classify_size(val)[1], val
    if claims and max(claims) < 30:
        return "founder", min(claims)
    if claims and min(claims) >= 30:
        return "hiring_manager", min(claims)
    bands = [
        *(site_info.get("size_bands") or ()),
        *(info.get("listing_bands") or ()),
        *(wikidata_info.get("size_bands") or ()),
        *((free_hc_info or {}).get("size_bands") or ()),
    ]
    if bands:
        lo, hi = max(b[0] for b in bands), min(b[1] for b in bands)
        if lo <= hi:
            if hi < 30:
                return "founder", lo
            if lo >= 30:
                return "hiring_manager", lo
    return company_size(old)[1], old.get("employee_count")


def _provisional_target_role(info, site_info, wikidata_info, free_hc_info):
    return _provisional_headcount(info, site_info, wikidata_info, free_hc_info)[0]


def _has_free_target_email(domain, info, site_info, wikidata_info, target_role):
    blocked = set(info.get("blocked_emails") or ())
    blocked.update(site_info.get("excluded_emails") or ())
    depts = info.get("search_departments", sorted(info.get("departments") or ()))
    if target_role == "hiring_manager" and info.get("all_jobs_have_manager"):
        return True
    existing = info.get("existing") or {}
    if target_role != "unknown" and (target_role != "hiring_manager" or not info.get("uncovered_dept_gaps")):
        disc = existing.get("discovery") if isinstance(existing.get("discovery"), dict) else {}
        checks = disc.get("checks") or {}
        mx_hosts = disc.get("mx_hosts") if isinstance(disc.get("mx_hosts"), dict) else {}
        ex_domain = (existing.get("domain") or domain or "").lower()
        ex_blocked = blocked | set(disc.get("blocked_emails") or ())
        all_depts = sorted(info.get("departments") or ())
        for person in company_candidates(existing):
            email = work_email(person.get("email"), domain)
            if not email or email in ex_blocked:
                continue
            if role_category(person.get("title")) in {"hr", "recruiter"}:
                continue
            em_host = email.partition("@")[2]
            host_mx = (
                mx_hosts.get(em_host)
                if em_host != ex_domain and isinstance(mx_hosts.get(em_host), bool)
                else existing.get("mx_valid")
            )
            status = (
                candidate_status(person, em_host, host_mx)
                if em_host != ex_domain and isinstance(mx_hosts.get(em_host), bool)
                else person.get("email_status")
            )
            if _norm_check_status(checks.get(email, status)) in {"verified", "mx_valid"} and matches_target(
                person.get("title"), target_role, all_depts
            ):
                return True
    people = [
        *(site_info.get("people") or ()),
        *(wikidata_info.get("people") or ()),
        *(info.get("job_managers") or ()),
    ]
    for _, jd in info.get("openings") or ():
        people.extend(jd.get("candidates") or ())
    for person in people:
        email = work_email(person.get("email"), domain)
        if not email or email in blocked:
            continue
        if role_category(person.get("title")) in {"hr", "recruiter"}:
            continue
        if target_role == "unknown" or matches_target(person.get("title"), target_role, depts):
            return True
    return False


def _fetch_free_signals(
    domain,
    info,
    skip_site_crawl=False,
    skip_wikidata=False,
    *,
    skip_free_headcount=False,
    skip_web_discovery=False,
    sec_tickers_cache=None,
    sec_cache_lock=None,
    free_hc_state=None,
    free_hc_lock=None,
    web_state=None,
    web_cache=None,
    web_lock=None,
    run_deadline=None,
):
    """Thread-safe free checks (MX + site crawl/SPA + Wikidata + free headcount + public web)."""
    errors = []
    mx_valid, mail_provider = None, None
    site_info = {
        "emails": [],
        "company_linkedin_url": None,
        "company_linkedin_source": None,
        "people": [],
        "excluded_people": [],
        "excluded_emails": [],
        "employee_count": None,
        "headcount_source": None,
        "spa_likely": False,
        "cms_hints": [],
        "spa_payload_types": [],
        "wikidata_qid": None,
        "departments": sorted(info["departments"]),
    }
    wikidata_info = {
        "qid": None,
        "employee_count": None,
        "size_bands": [],
        "company_linkedin_url": None,
        "people": [],
    }
    web_only_refresh = bool(info.get("web_only_refresh"))
    existing = info.get("existing") or {}
    session = requests.Session()
    session.trust_env = False
    need_crawl_session = not (
        (web_only_refresh or (skip_site_crawl and skip_free_headcount)) and skip_web_discovery
    )
    crawl_session = _configure_crawl_session(requests.Session()) if need_crawl_session else None
    try:
        if web_only_refresh and isinstance(existing.get("mx_valid"), bool):
            mx_valid = existing["mx_valid"]
        else:
            try:
                if check_mx is _DEFAULT_CHECK_MX:
                    mx_valid, mail_provider, _ = check_mx_details(domain, session=session)
                else:
                    mx_valid = check_mx(domain, session=session)
            except Exception as exc:
                errors.append(f"mx:{type(exc).__name__}")
        if not skip_site_crawl and not web_only_refresh:
            try:
                site_info.update(
                    crawl_company_site(
                        domain,
                        info["company_website"],
                        session=crawl_session,
                        company_name=info.get("company_name", ""),
                        manager_names=info.get("manager_names", ()),
                        departments=info.get("search_departments", info["departments"]),
                    )
                )
            except Exception as exc:
                errors.append(f"crawl:{type(exc).__name__}")
            for rb in site_info.get("robots_blocked") or ():
                errors.append(f"robots_blocked:{rb}")
        if not skip_wikidata and not web_only_refresh:
            try:
                wikidata_info = fetch_wikidata_company(
                    domain, company_name=info.get("company_name", ""), session=session
                )
            except Exception as exc:
                errors.append(f"wikidata:{type(exc).__name__}")

        free_hc_info = None
        if not skip_free_headcount and not web_only_refresh:
            titles = tuple(info.get("job_titles") or ())
            need_ext_hc = not _is_domain_headcount_resolved(info, site_info, wikidata_info)
            try:
                if need_ext_hc:
                    ext_sources = ("open_role_floor", "companies_house", "nordic_registry", "wikipedia")
                    free_hc_info = lookup_free_headcount(
                        domain,
                        info.get("company_name", ""),
                        open_job_titles=titles,
                        countries=_extract_job_countries(info),
                        session=crawl_session,
                        is_safe_url=is_safe_public_url,
                        deadline=run_deadline,
                        sources=ext_sources,
                        respect_country_filters=True,
                        sec_tickers_cache=sec_tickers_cache,
                        state=free_hc_state,
                        state_lock=free_hc_lock,
                    )
                    # Serialize only until SEC ticker map is populated or records a fetch failure.
                    sec_countries = _extract_job_countries(info)
                    sec_cached = sec_tickers_cache is not None and (
                        "data" in sec_tickers_cache or "error" in sec_tickers_cache
                    )
                    if sec_tickers_cache is not None and sec_cache_lock is not None and not sec_cached:
                        with sec_cache_lock:
                            sec_res = lookup_free_headcount(
                                domain,
                                info.get("company_name", ""),
                                countries=sec_countries,
                                session=crawl_session,
                                is_safe_url=is_safe_public_url,
                                deadline=run_deadline,
                                sources=("sec_edgar",),
                                respect_country_filters=True,
                                sec_tickers_cache=sec_tickers_cache,
                                state=free_hc_state,
                                state_lock=free_hc_lock,
                            )
                    else:
                        sec_res = lookup_free_headcount(
                            domain,
                            info.get("company_name", ""),
                            countries=sec_countries,
                            session=crawl_session,
                            is_safe_url=is_safe_public_url,
                            deadline=run_deadline,
                            sources=("sec_edgar",),
                            respect_country_filters=True,
                            sec_tickers_cache=sec_tickers_cache,
                            state=free_hc_state,
                            state_lock=free_hc_lock,
                        )
                    free_hc_info["claims"].extend(sec_res.get("claims") or ())
                    free_hc_info["source_statuses"].update(sec_res.get("source_statuses") or {})
                    free_hc_info["headcount_claims"] = sorted(
                        set(free_hc_info.get("headcount_claims") or ()) | set(sec_res.get("headcount_claims") or ())
                    )
                    free_hc_info["size_bands"] = sorted(
                        set(map(tuple, free_hc_info.get("size_bands") or ()))
                        | set(map(tuple, sec_res.get("size_bands") or ()))
                    )
                elif len(titles) >= 30:
                    free_hc_info = lookup_free_headcount(
                        domain,
                        info.get("company_name", ""),
                        open_job_titles=titles,
                        sources=("open_role_floor",),
                    )
            except Exception as exc:
                errors.append(f"free_hc:{type(exc).__name__}")
            if free_hc_info:
                site_info["free_headcount"] = free_hc_info

        if not skip_web_discovery:
            prov_role, prov_count = _provisional_headcount(info, site_info, wikidata_info, free_hc_info)
            if (info.get("rediscover") or (prov_role == "hiring_manager" and info.get("uncovered_dept_gaps"))
                    or not _has_free_target_email(domain, info, site_info, wikidata_info, prov_role)):
                local_cache = {}
                if web_lock is not None and web_cache is not None:
                    with web_lock:
                        local_cache = dict(web_cache)
                elif web_cache is not None:
                    local_cache = web_cache
                try:
                    cursor = (existing.get("discovery") or {}).get("search_cursor", 0)
                    gap_source = (
                        info.get("search_gaps", ())
                        if info.get("rediscover")
                        else info.get("uncovered_dept_gaps", ())
                    )
                    plan = search_plan(
                        info.get("company_name") or domain, gap_source,
                        prov_count, cursor,
                    ) if prov_role == "hiring_manager" else []
                    web_res = discover_web_contacts(
                        domain,
                        info.get("company_name", ""),
                        target_role=prov_role,
                        departments=info.get("search_departments", sorted(info["departments"])),
                        manager_names=info.get("manager_names", ()),
                        reporting_titles=info.get("reporting_titles", ()),
                        session=crawl_session,
                        is_safe_url=is_safe_public_url,
                        planned_queries=plan, max_queries=len(plan) or 3,
                        max_github_requests=6,
                        deadline=run_deadline,
                        state=web_state,
                        state_lock=web_lock,
                        cache=local_cache,
                    )
                    for url, page in web_res.pop("company_pages", []):
                        for count in _headcounts(page):
                            site_info["text_counts"] = [*(site_info.get("text_counts") or []), count]
                            _record_headcount_evidence(site_info.setdefault("headcount_evidence", {}),
                                                       "site_text", count=count, url=url)
                        site_info["size_bands"] = [*(site_info.get("size_bands") or []), *_size_bands(page)]
                    if plan:
                        queries_run = web_res.get("queries_run") or []
                        info["search_cursor"] = cursor + len(set(queries_run))
                        info["web_search_empty"] = not bool(queries_run)
                    else:
                        info["web_search_empty"] = True
                    site_info["web_discovery"] = web_res
                except Exception as exc:
                    if info.get("rediscover"):
                        info["web_search_empty"] = True
                    errors.append(f"web:{type(exc).__name__}")
                finally:
                    if web_lock is not None and web_cache is not None and local_cache:
                        with web_lock:
                            web_cache.update(local_cache)
            elif info.get("rediscover"):
                info["web_search_empty"] = True
        elif info.get("rediscover"):
            info["web_search_empty"] = True
    finally:
        session.close()
        if crawl_session is not None:
            crawl_session.close()
    return mx_valid, mail_provider, site_info, wikidata_info, errors


def _norm_check_status(raw):
    s = str(raw or "").strip().lower()
    if s in {"valid", "verified"}:
        return "verified"
    if s in {"invalid", "bounced", "undeliverable"}:
        return "invalid"
    if s in {"accept_all", "accept-all", "catch_all", "catch-all", "risky"}:
        return "accept_all"
    return s or "unknown"


def _check_is_fresh(email, checks, checks_at, now, unknown_ttl_days=UNKNOWN_CHECK_RETRY_DAYS):
    if email not in checks:
        return False
    if _norm_check_status(checks.get(email)) != "unknown":
        return True
    ts = (checks_at or {}).get(email)
    # Legacy rows without timestamps stay cached to avoid surprise re-check spend.
    return True if not ts else _is_recent_iso(ts, unknown_ttl_days, now)


def _cap_llm_cache(existing_cache, new_cache, limit=MAX_LLM_CACHE_ENTRIES):
    merged = {**(existing_cache or {})}
    for k, v in (new_cache or {}).items():
        merged.pop(k, None)
        merged[k] = v
    if len(merged) > limit:
        for k in list(merged)[: len(merged) - limit]:
            merged.pop(k, None)
    return merged


def _run_free_checks_parallel(todo, fn, workers, run_deadline):
    """Run free checks in daemon threads so a soft timeout never hangs interpreter exit."""
    work_q = queue.Queue()
    for item in todo:
        work_q.put(item)
    done_q = queue.Queue()

    def _worker():
        while True:
            if run_deadline is not None and time.monotonic() >= run_deadline:
                return
            try:
                dom, info = work_q.get_nowait()
            except queue.Empty:
                return
            try:
                res = fn(dom, info)
            except Exception as exc:
                res = (
                    None,
                    None,
                    {"emails": [], "company_linkedin_url": None, "people": [], "departments": []},
                    {},
                    [f"free:{type(exc).__name__}"],
                )
            done_q.put((dom, res))

    threads = [threading.Thread(target=_worker, daemon=True) for _ in range(min(workers, len(todo)))]
    for t in threads:
        t.start()
    results = {}
    budget_stopped = False
    while len(results) < len(todo):
        if run_deadline is not None:
            rem = run_deadline - time.monotonic()
            if rem <= 0:
                budget_stopped = True
                break
            wait = min(rem, 0.25)
        else:
            wait = 0.25
        try:
            dom, res = done_q.get(timeout=wait)
            results[dom] = res
        except queue.Empty:
            if not any(t.is_alive() for t in threads):
                break
    # Drain any result that finished right before exit.
    while not done_q.empty():
        dom, res = done_q.get_nowait()
        results.setdefault(dom, res)
    if len(results) < len(todo) and run_deadline is not None and time.monotonic() >= run_deadline:
        budget_stopped = True
    return results, budget_stopped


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


def _enrich_prepare(
    domain,
    info,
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
    llm_extractor=None,
    precomputed_llm_site=None,
):
    """Prepare free signals, headcount routing, candidates, and subdomain MX cache."""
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
                        manager_names=info.get("manager_names", ()),
                        departments=info.get("search_departments", info["departments"]),
                    )
                )
            except Exception as exc:
                errors.append(f"crawl:{type(exc).__name__}")
            for rb in site_info.get("robots_blocked") or ():
                errors.append(f"robots_blocked:{rb}")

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
    company_li_source = site_info.get("company_linkedin_source") if site_info.get("company_linkedin_url") else None
    if wikidata_info.get("company_linkedin_url") and not site_info.get("company_linkedin_url"):
        site_info["company_linkedin_url"] = wikidata_info["company_linkedin_url"]
        company_li_source = "wikidata"
    if wikidata_info.get("people"):
        candidates.extend(wikidata_info["people"])

    old = info.get("existing") or {}
    if mx_valid is None:
        mx_valid = old.get("mx_valid")
    if not site_info.get("company_linkedin_url") and old.get("company_linkedin_url"):
        site_info["company_linkedin_url"] = old.get("company_linkedin_url")
        company_li_source = "cached"

    free_hc_info = site_info.get("free_headcount") or {}
    web_info = site_info.get("web_discovery") or {}
    if web_info.get("company_linkedin_url") and not site_info.get("company_linkedin_url"):
        site_info["company_linkedin_url"] = web_info["company_linkedin_url"]
        company_li_source = "web_search"

    prior_discovery = old.get("discovery") if isinstance(old.get("discovery"), dict) else {}
    merged_email_sources = dict(prior_discovery.get("email_sources") or {})
    merged_email_sources.update(site_info.get("email_sources") or {})
    for em, src_url in (web_info.get("email_sources") or {}).items():
        if src_url:
            merged_email_sources.setdefault(em, src_url)

    blocked = set(info.get("blocked_emails") or ())
    blocked.update(prior_discovery.get("blocked_emails") or ())
    blocked.update(_clean_email(em) for em in (site_info.get("excluded_emails") or ()) if _clean_email(em))
    blocked.update(_clean_email(em) for em in (web_info.get("excluded_emails") or ()) if _clean_email(em))
    for excl_list in (site_info.get("excluded_people") or (), web_info.get("excluded_people") or ()):
        for excl in excl_list:
            if isinstance(excl, dict) and (em := _clean_email(excl.get("email"))):
                blocked.add(em)

    claims = {}
    headcount_evidence = {}
    free_hc_reported_bands = []
    free_hc_listing_bands = []
    free_hc_by_source = defaultdict(list)
    for fc in free_hc_info.get("claims") or ():
        if not isinstance(fc, dict) or fc.get("status") != "ok":
            continue
        f_src = fc.get("source") or "free_headcount"
        if count := _parse_int_count(fc.get("count")):
            free_hc_by_source[f_src].append(count)
            _record_headcount_evidence(
                headcount_evidence, f_src, count=count,
                url=fc.get("source_url"), raw_text=fc.get("raw_text"),
            )
        elif fc.get("min") is not None and fc.get("max") is not None:
            lo = _parse_int_count(fc.get("min"))
            hi = _parse_int_count(fc.get("max"))
            if lo and hi and lo <= hi:
                if f_src == "open_role_floor":
                    free_hc_listing_bands.append((lo, hi))
                else:
                    free_hc_reported_bands.append((lo, hi))
                _record_headcount_evidence(
                    headcount_evidence, f_src, lo=lo, hi=hi,
                    url=fc.get("source_url"), raw_text=fc.get("raw_text"),
                )

    for ev_map in (site_info.get("headcount_evidence"), wikidata_info.get("headcount_evidence")):
        if isinstance(ev_map, dict):
            for src_k, entries in ev_map.items():
                for ev in entries or ():
                    if isinstance(ev, dict):
                        _record_headcount_evidence(
                            headcount_evidence, src_k,
                            count=ev.get("count"), lo=ev.get("min"), hi=ev.get("max"),
                            url=ev.get("url"), raw_text=ev.get("raw_text"),
                        )
    if not wikidata_info.get("headcount_evidence") and wikidata_info.get("qid"):
        wd_url = f"https://www.wikidata.org/wiki/{wikidata_info['qid']}"
        if wd_cnt := _parse_int_count(wikidata_info.get("employee_count")):
            _record_headcount_evidence(headcount_evidence, "wikidata", count=wd_cnt, url=wd_url, raw_text=f"P1128={wd_cnt}")
        for lo, hi in wikidata_info.get("size_bands") or ():
            _record_headcount_evidence(headcount_evidence, "wikidata", lo=lo, hi=hi, url=wd_url)
    for ev in info.get("llm_headcount_evidence") or ():
        if isinstance(ev, dict) and ev.get("status") == "ok":
            _record_headcount_evidence(
                headcount_evidence, ev.get("source") or "llm_jd",
                count=ev.get("count"), lo=ev.get("min"), hi=ev.get("max"),
                url=ev.get("source_url") or ev.get("url"), raw_text=ev.get("raw_text"),
            )

    has_split_site_counts = any(k in site_info for k in ("structured_counts", "spa_counts", "text_counts"))
    site_claim_sources = (
        [
            ("jsonld", site_info.get("structured_counts") or ()),
            ("spa", site_info.get("spa_counts") or ()),
            ("site_text", site_info.get("text_counts") or ()),
        ]
        if has_split_site_counts
        else [(site_info.get("headcount_source") or "site_text",
               site_info.get("headcount_claims") or [site_info.get("employee_count")])]
    )
    claim_sources = [
        *site_claim_sources,
        ("wikidata", [wikidata_info.get("employee_count")]),
        ("company_description", info.get("company_description", ())),
        ("job_description", info.get("job_description", ())),
        *((f_src, vals) for f_src, vals in free_hc_by_source.items()),
        *((l_src, vals) for l_src, vals in (info.get("llm_headcount_claims") or {}).items()),
    ]
    for source, values in claim_sources:
        if counts := sorted({n for value in values if (n := _parse_int_count(value))}):
            claims[source] = counts
    distinct = {n for counts in claims.values() for n in counts}
    employee_count, headcount_source = None, None
    listing_bands = sorted(set(map(tuple, info.get("listing_bands", ()))) | set(free_hc_listing_bands))
    weak_listing_bands = set(map(tuple, info.get("listing_bands", ())))
    auth_listing_bands = set(free_hc_listing_bands)
    site_bands = sorted(set(map(tuple, site_info.get("size_bands") or ())))
    auth_site_bands = set(map(tuple, site_info.get("structured_size_bands") or ()))
    weak_site_bands = set(map(tuple, site_info.get("weak_site_bands") or ())) | (set(site_bands) - auth_site_bands)
    site_bands = sorted(set(site_bands) | auth_site_bands | weak_site_bands)
    auth_reported_bands = set(map(tuple, wikidata_info.get("size_bands") or ())) | set(free_hc_reported_bands)
    weak_reported_bands = set(map(tuple, info.get("llm_size_bands") or ()))
    reported_bands = sorted(auth_reported_bands | weak_reported_bands)

    llm_site_info = precomputed_llm_site if isinstance(precomputed_llm_site, dict) else None
    if llm_site_info is None and llm_extractor is not None and getattr(llm_extractor, "enabled", False):
        site_sample = site_info.get("site_text_sample") or ""
        has_prelim_email = _has_free_target_email(
            domain, info, site_info, wikidata_info,
            _provisional_target_role(info, site_info, wikidata_info, free_hc_info),
        )
        need_site_llm = bool(site_sample) and (
            (not has_prelim_email and not web_info.get("people"))
            or (not distinct and not site_bands and not listing_bands and not reported_bands)
        )
        if need_site_llm:
            try:
                llm_site_info = extract_with_llm(
                    site_sample,
                    kind="site",
                    domain=domain,
                    company_name=info.get("company_name", ""),
                    source_url=info.get("company_website"),
                    client=llm_extractor,
                )
            except Exception as exc:
                errors.append(f"llm_site:{type(exc).__name__}")
    if isinstance(llm_site_info, dict):
        for excl in llm_site_info.get("excluded_people") or ():
            if isinstance(excl, dict) and (em := _clean_email(excl.get("email"))):
                blocked.add(em)
        llm_counts = sorted({
            n for v in (llm_site_info.get("headcount_claims") or ()) if (n := _parse_int_count(v))
        })
        if llm_counts:
            claims["llm_site"] = llm_counts
            distinct.update(llm_counts)
        for ev in llm_site_info.get("claims") or ():
            if isinstance(ev, dict) and ev.get("status") == "ok":
                _record_headcount_evidence(
                    headcount_evidence, ev.get("source") or "llm_site",
                    count=ev.get("count"), lo=ev.get("min"), hi=ev.get("max"),
                    url=ev.get("source_url") or ev.get("url"), raw_text=ev.get("raw_text"),
                )
        for b in llm_site_info.get("size_bands") or ():
            if isinstance(b, (list, tuple)) and len(b) == 2:
                lo, hi = _parse_int_count(b[0]), _parse_int_count(b[1])
                if lo and hi and lo <= hi:
                    weak_reported_bands.add((lo, hi))
        reported_bands = sorted(auth_reported_bands | weak_reported_bands)
        for person in llm_site_info.get("people") or ():
            if isinstance(person, dict):
                if role_category(person.get("title")) in {"hr", "recruiter"}:
                    if em := _clean_email(person.get("email")):
                        blocked.add(em)
                    continue
                candidates.append(person)
                if person.get("email") and person.get("source_url"):
                    merged_email_sources.setdefault(person["email"], person["source_url"])

    prior_source = old.get("headcount_source")
    prior = _parse_int_count(old.get("employee_count"))
    used_cached_prior = False
    if (prior and prior_source in _AUTH_HC_SOURCES
            and set(claims) <= _WEAK_HC_SOURCES):
        used_cached_prior = True
        if distinct or listing_bands or site_bands or reported_bands:
            claims["cached"] = [prior]
        distinct.add(prior)
        if distinct == {prior}:
            headcount_source = prior_source

    # Authoritative claims/bands decide routing when they agree on one side of 30;
    # weak prose/LLM/JD claims stay in discovery for auditability without vetoing them.
    auth_distinct = {
        n for src, vals in claims.items()
        if src in _AUTH_HC_SOURCES or src == "cached"
        for n in vals
    }
    auth_bands = [*auth_site_bands, *auth_listing_bands, *auth_reported_bands]
    auth_band_ok = not auth_bands or max(b[0] for b in auth_bands) <= min(b[1] for b in auth_bands)
    auth_mins = [*auth_distinct, *(b[0] for b in auth_bands)]
    auth_maxs = [*auth_distinct, *(b[1] for b in auth_bands)]
    auth_side = (
        ("<30" if max(auth_maxs) < 30 else (">=30" if min(auth_mins) >= 30 else None))
        if (auth_mins and auth_band_ok) else None
    )
    if auth_side:
        if auth_distinct:
            route_distinct = set(auth_distinct)
        else:
            route_distinct = set()
            for src, vals in claims.items():
                if src in _WEAK_HC_SOURCES:
                    route_distinct.update(n for n in vals if (n >= 30 if auth_side == ">=30" else n < 30))
        eff_bands = [
            *auth_bands,
            *(b for b in (weak_site_bands | weak_listing_bands | weak_reported_bands)
              if (b[0] >= 30 if auth_side == ">=30" else b[1] < 30)),
        ]
    else:
        route_distinct = set(distinct)
        eff_bands = [*site_bands, *listing_bands, *reported_bands]

    if used_cached_prior:
        prior_ev = prior_discovery.get("headcount_evidence")
        ev_target = prior_source if route_distinct == {prior} else "cached"
        if isinstance(prior_ev, dict) and prior_ev.get(prior_source):
            for ev in prior_ev[prior_source]:
                if isinstance(ev, dict):
                    _record_headcount_evidence(
                        headcount_evidence, ev_target,
                        count=ev.get("count"), lo=ev.get("min"), hi=ev.get("max"),
                        url=ev.get("url"), raw_text=ev.get("raw_text"),
                    )
        elif ev_target == "cached":
            _record_headcount_evidence(headcount_evidence, "cached", count=prior)

    def _safe_hi(vals, lo_bound, hi_bound):
        if hi_bound == 5_000_000 and vals:
            return max(max(vals), lo_bound)
        return max(hi_bound, *vals) if vals else hi_bound

    bounds = {}
    if len(route_distinct) == 1:
        single = next(iter(route_distinct))
        if used_cached_prior and single == prior:
            single_src = prior_source
        else:
            single_src = next((s for s, vals in claims.items() if single in vals and s in _AUTH_HC_SOURCES), None)
        employee_count = single
        headcount_source = headcount_source or single_src or next(s for s, vals in claims.items() if single in vals)
    elif route_distinct and (max(route_distinct) < 30 or min(route_distinct) >= 30):
        # Different snapshots can still agree on routing. Surface the spread.
        headcount_source = "reported_range"
        bounds = {"employee_min": min(route_distinct), "employee_max": max(route_distinct)}
    elif route_distinct:
        headcount_source = "conflict"
        bounds = {"employee_min": min(route_distinct), "employee_max": max(route_distinct)}
    if eff_bands:
        lo, hi = max(b[0] for b in eff_bands), min(b[1] for b in eff_bands)
        all_pts = sorted(route_distinct)
        same_side = bool(
            (lo >= 30 and (not all_pts or all_pts[0] >= 30))
            or (hi < 30 and (not all_pts or all_pts[-1] < 30))
        )
        if lo > hi:
            employee_count, headcount_source = None, "conflict"
            b_min = min([*(b[0] for b in eff_bands), *all_pts])
            bounds = {"employee_min": b_min, "employee_max": _safe_hi(all_pts, max(b[0] for b in eff_bands), max(b[1] for b in eff_bands))}
        elif any(not lo <= n <= hi for n in route_distinct):
            employee_count = None
            headcount_source = "reported_range" if (same_side and headcount_source != "conflict") else "conflict"
            bounds = {"employee_min": min([lo, *all_pts]), "employee_max": _safe_hi(all_pts, lo, hi)}
        elif not headcount_source:
            bounds = {"employee_min": lo, "employee_max": hi}
            headcount_source = (
                "site_range" if site_bands else ("reported_range" if (auth_reported_bands or weak_reported_bands) else "listing_range")
            )
    size_bucket, target_role, is_fuzzy = company_size({
        "employee_count": employee_count, "headcount_source": headcount_source, **bounds,
    })

    departments = info.get("search_departments", sorted(info["departments"]))
    all_depts = sorted(info["departments"])
    manager_names = info.get("manager_names", ())
    reporting_titles = info.get("reporting_titles", ())

    now = now or datetime.now(timezone.utc)
    prior_paid_at = prior_discovery.get("paid_attempted_at")
    prior_paid_depts = set(prior_discovery.get("paid_departments") or ())
    prior_paid_managers = set(prior_discovery.get("paid_manager_names") or ())
    paid_cooldown_active = _is_recent_iso(prior_paid_at, refresh_days, now)
    is_hm = target_role == "hiring_manager"
    new_paid_work = is_hm and (
        bool(set(departments) - prior_paid_depts)
        or bool(set(manager_names) - prior_paid_managers)
    )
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

    # A failed verification must make the next provider eligible. Reuse prior
    # verdicts so we never pay twice to verify the same address — and apply them
    # even when Hunter is disabled, --skip-paid is set, or domain MX is not True.
    checks = dict(prior_discovery.get("checks") or {})
    checks_at = dict(prior_discovery.get("checks_at") or {})

    def eligible(people):
        return _apply_email_checks([p for p in people if _clean_email(p.get("email")) not in blocked], checks)

    for web_person in web_info.get("people") or ():
        if isinstance(web_person, dict):
            if role_category(web_person.get("title")) in {"hr", "recruiter"}:
                if em := _clean_email(web_person.get("email")):
                    blocked.add(em)
                continue
            candidates.append(web_person)
            if web_person.get("email") and web_person.get("source_url"):
                merged_email_sources.setdefault(web_person["email"], web_person["source_url"])

    site_people = eligible(site_info.get("people") or [])
    all_emails = list(dict.fromkeys([*(site_info.get("emails") or ()), *(web_info.get("emails") or ())]))
    candidates.extend(published_name_matches(
        domain,
        [*site_people, *candidates],
        all_emails,
        manager_names,
        allow_founder_first_name=(target_role == "founder"),
    ))
    candidates = eligible(candidates)
    job_managers = eligible(info.get("job_managers", ()))
    job_leads = eligible(info.get("job_leads", ()))
    site_info["people"] = site_people
    site_info["email_sources"] = merged_email_sources

    email_host_mx_cache = {domain: mx_valid}
    for bucket in (candidates, site_people, job_managers, job_leads):
        for person in bucket:
            email = work_email(person.get("email"), domain)
            if not email:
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

    return {
        "domain": domain, "info": info, "old": old, "prior_discovery": prior_discovery,
        "errors": errors, "mx_valid": mx_valid, "mail_provider": mail_provider,
        "site_info": site_info, "free_hc_info": free_hc_info, "web_info": web_info,
        "company_li_source": company_li_source, "merged_email_sources": merged_email_sources,
        "blocked": blocked, "claims": claims, "headcount_evidence": headcount_evidence,
        "employee_count": employee_count, "headcount_source": headcount_source,
        "listing_bands": listing_bands, "site_bands": site_bands, "reported_bands": reported_bands,
        "bounds": bounds, "size_bucket": size_bucket, "target_role": target_role, "is_fuzzy": is_fuzzy,
        "all_depts": all_depts, "manager_names": manager_names, "reporting_titles": reporting_titles,
        "now": now, "prior_paid_at": prior_paid_at, "prior_paid_depts": prior_paid_depts,
        "prior_paid_managers": prior_paid_managers, "paid_cooldown_active": paid_cooldown_active,
        "is_hm": is_hm, "departments": departments, "search_depts": search_depts,
        "search_managers": search_managers, "checks": checks, "checks_at": checks_at,
        "candidates": candidates, "site_people": site_people, "job_managers": job_managers,
        "job_leads": job_leads, "email_host_mx_cache": email_host_mx_cache,
        "skip_site_crawl": skip_site_crawl,
    }


_PROVIDER_VERIFY_RANK = {
    "apollo": 0, "hunter": 0, "snov": 0,
    "jd_direct": 0, "jd_named_manager": 0, "jd_consensus": 0,
    "site_crawl": 1, "jsonld": 1, "spa": 1, "wikidata": 1, "llm_jd": 1, "llm_site": 1,
    "github_public": 2, "web_press_release": 2,
    "site_name_match": 3, "web_search": 3,
}


def _enrich_verify(ctx, hunter):
    ctx["verified_this_run"] = False
    ctx["hunter_verify_calls"] = 0
    if not hunter or hunter.disabled:
        return
    tracker = getattr(hunter, "tracker", None)
    domain = ctx["domain"]
    checks = ctx["checks"]
    checks_at = ctx.setdefault("checks_at", {})
    now = ctx.get("now") or datetime.now(timezone.utc)
    email_host_mx_cache = ctx["email_host_mx_cache"]
    target_role = ctx["target_role"]
    all_depts = ctx["all_depts"]
    verify_attempts = 0
    sorted_candidates = sorted(
        ctx["candidates"],
        key=lambda p: (
            not matches_target(p.get("title"), target_role, all_depts),
            _PROVIDER_VERIFY_RANK.get(p.get("provider"), 3),
        ),
    )
    for bucket in (ctx["job_managers"], ctx["job_leads"], sorted_candidates, ctx["site_people"]):
        for person in bucket:
            if hunter.disabled or (
                tracker is not None and hasattr(tracker, "can_spend") and not tracker.can_spend("hunter", 0.5)
            ):
                return
            email = work_email(person.get("email"), domain)
            if not email:
                continue
            if _check_is_fresh(email, checks, checks_at, now):
                person["email_status"] = _norm_check_status(checks[email])
                continue
            email_host = email.partition("@")[2]
            host_mx = email_host_mx_cache.get(email_host)
            if host_mx is not True:
                continue
            is_job_lead = (
                target_role == "hiring_manager"
                and person.get("provider") == "jd_direct"
                and str(person.get("title") or "").endswith(" (job listing)")
            )
            # Check raw normalized status so Hunter can also verify the 6 free
            # routes that candidate_status() caps at "unverified" until checked.
            if (normalize_email_status(person.get("email_status"), email, host_mx) != "mx_valid"
                    or (not is_job_lead and not matches_target(person.get("title"), target_role, all_depts))):
                continue
            if verify_attempts >= MAX_HUNTER_VERIFICATIONS_PER_DOMAIN:
                continue
            verify_attempts += 1
            ctx["hunter_verify_calls"] += 1
            verdict = hunter.verify_email(email)
            if verdict:
                norm = _norm_check_status(verdict)
                checks[email] = norm
                checks_at[email] = now.isoformat()
                person["email_status"] = norm
                ctx["verified_this_run"] = True


def _enrich_finalize(ctx, apollo, hunter, snov):
    domain = ctx["domain"]
    info = ctx["info"]
    old = ctx["old"]
    prior_discovery = ctx["prior_discovery"]
    errors = ctx["errors"]
    mx_valid = ctx["mx_valid"]
    mail_provider = ctx["mail_provider"]
    site_info = ctx["site_info"]
    free_hc_info = ctx["free_hc_info"]
    web_info = ctx["web_info"]
    company_li_source = ctx["company_li_source"]
    merged_email_sources = ctx["merged_email_sources"]
    blocked = ctx["blocked"]
    claims = ctx["claims"]
    headcount_evidence = ctx["headcount_evidence"]
    employee_count = ctx["employee_count"]
    headcount_source = ctx["headcount_source"]
    listing_bands = ctx["listing_bands"]
    site_bands = ctx["site_bands"]
    reported_bands = ctx["reported_bands"]
    bounds = dict(ctx["bounds"])
    size_bucket, target_role, is_fuzzy = ctx["size_bucket"], ctx["target_role"], ctx["is_fuzzy"]
    ctx["all_depts"]
    departments = ctx["departments"]
    manager_names = ctx["manager_names"]
    reporting_titles = ctx["reporting_titles"]
    now = ctx["now"]
    prior_paid_at = ctx["prior_paid_at"]
    prior_paid_depts = ctx["prior_paid_depts"]
    prior_paid_managers = ctx["prior_paid_managers"]
    paid_cooldown_active = ctx["paid_cooldown_active"]
    search_depts = ctx["search_depts"]
    search_managers = ctx["search_managers"]
    checks = ctx["checks"]
    checks_at = ctx.setdefault("checks_at", {})
    candidates = ctx["candidates"]
    site_people = ctx["site_people"]
    job_managers = ctx["job_managers"]
    email_host_mx_cache = ctx["email_host_mx_cache"]
    skip_site_crawl = ctx["skip_site_crawl"]

    apollo_ready = bool(apollo and not apollo.disabled)
    new_paid_work = ctx["is_hm"] and (
        bool(set(departments) - prior_paid_depts)
        or (apollo_ready and bool(set(manager_names) - prior_paid_managers))
    )
    paid_allowed = headcount_source != "conflict" and mx_valid is not False and (not paid_cooldown_active or new_paid_work)
    hunter_snov_allowed = paid_allowed and not (paid_cooldown_active and new_paid_work and not search_depts)

    def eligible(people):
        return _apply_email_checks([p for p in people if _clean_email(p.get("email")) not in blocked], checks)

    def _host_mx(email):
        host = email.partition("@")[2]
        return email_host_mx_cache.get(host, mx_valid if host == domain else None)

    def _has_direct():
        if (target_role == "hiring_manager" and info.get("all_jobs_have_manager")
                and all((em := work_email(c.get("email"), domain))
                        and candidate_status(c, em.partition("@")[2], _host_mx(em)) in {"verified", "mx_valid"}
                        for c in job_managers)):
            return True
        people = candidates + site_people + eligible(company_candidates(old))
        return any(
            matches_target(c.get("title"), target_role, departments)
            and (em := work_email(c.get("email"), domain))
            and candidate_status(c, em.partition("@")[2], _host_mx(em)) in {"verified", "mx_valid"}
            for c in people
        )

    def _merge_hc_bounds(count, prov_name):
        nonlocal employee_count, headcount_source, bounds, hunter_snov_allowed
        if bounds:
            b_lo, b_hi = bounds["employee_min"], bounds["employee_max"]
            same_side = (count >= 30 and b_lo >= 30) or (count < 30 and b_hi < 30)
            if b_lo <= count <= b_hi:
                employee_count, headcount_source = count, prov_name
                bounds = {}
            elif same_side:
                hi_cap = max(count, b_lo) if b_hi == 5_000_000 else max(count, b_hi)
                employee_count, headcount_source = None, "reported_range"
                bounds = {"employee_min": min(count, b_lo), "employee_max": hi_cap}
            else:
                hi_cap = max(count, b_lo) if b_hi == 5_000_000 else max(count, b_hi)
                employee_count, headcount_source = None, "conflict"
                bounds = {"employee_min": min(count, b_lo), "employee_max": hi_cap}
                if prov_name == "apollo":
                    hunter_snov_allowed = False
        else:
            employee_count, headcount_source = count, prov_name
            bounds = {}

    paid_attempted = False
    attempted_depts = set()
    attempted_managers = set()
    if paid_allowed and not _has_direct() and apollo and not apollo.disabled:
        try:
            emp, ap_li, ap_cands = apollo.enrich(
                domain, target_role, departments=search_depts, manager_names=search_managers,
                reporting_titles=reporting_titles,
                lookup_company=target_role == "unknown", bounds=bounds,
            )
            if count := _parse_int_count(emp):
                claims["apollo"] = [count]
                _record_headcount_evidence(headcount_evidence, "apollo", count=count, raw_text="organizations/enrich")
                _merge_hc_bounds(count, "apollo")
            ap_role = classify_size(employee_count)[1]
            ok, d_used, m_used = _provider_attempt_details(apollo, ap_role, search_depts, search_managers)
            if ok:
                paid_attempted = True
                attempted_depts.update(d_used)
                attempted_managers.update(m_used)
            if ap_li and not site_info.get("company_linkedin_url"):
                site_info["company_linkedin_url"] = ap_li
                company_li_source = "apollo"
            candidates.extend(ap_cands)
        except Exception as exc:
            errors.append(f"apollo:{type(exc).__name__}")

    size_bucket, target_role, is_fuzzy = company_size({
        "employee_count": employee_count, "headcount_source": headcount_source, **bounds,
    })
    if hunter_snov_allowed and target_role != "unknown" and not _has_direct() and hunter and not hunter.disabled:
        try:
            hunter_cands = hunter.enrich(domain, target_role, departments=search_depts)
            for hc in hunter_cands:
                em = work_email(hc.get("email"), domain)
                st = _norm_check_status(hc.get("email_status"))
                if em and st in {"verified", "invalid", "accept_all", "unknown"}:
                    prev_st = _norm_check_status(checks.get(em)) if em in checks else ""
                    if prev_st == "invalid":
                        continue
                    if (
                        not _check_is_fresh(em, checks, checks_at, now)
                        or (st in {"verified", "invalid"} and prev_st in {"unknown", "accept_all"})
                    ):
                        checks[em] = st
                        checks_at[em] = now.isoformat()
            candidates.extend(hunter_cands)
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
                domain, target_role, departments=search_depts, reporting_titles=reporting_titles, bounds=bounds,
            )
            if target_role == "unknown" and (count := _parse_int_count(snov_emp)):
                claims["snov"] = [count]
                _record_headcount_evidence(headcount_evidence, "snov", count=count, raw_text="v2/domain-search")
                _merge_hc_bounds(count, "snov")
                size_bucket, target_role, is_fuzzy = company_size({
                    "employee_count": employee_count, "headcount_source": headcount_source, **bounds,
                })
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
    candidates.extend(company_candidates(old))
    candidates = eligible(candidates)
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
        mx_hosts=email_host_mx_cache,
    )

    # Never clobber a previously verified primary contact with empty/weaker data on partial failure.
    old_em = _clean_email(old.get("primary_email"))
    old_st = _norm_check_status(checks.get(old_em, old.get("primary_email_verified"))) if old_em else "unknown"
    _st_rank = {"verified": 3, "mx_valid": 2, "unverified": 1, "unknown": 0, "invalid": -1}
    picked_st = _norm_check_status(picked.get("primary_email_verified"))
    if (
        old_em
        and old_st == "verified"
        and old_em not in blocked
        and mx_valid is not False
        and old.get("target_role") == target_role
        and (
            not picked.get("primary_email")
            or (errors and _st_rank.get(picked_st, 0) < _st_rank[old_st])
        )
    ):
        for field in (
            "primary_name", "primary_title", "primary_email", "primary_email_type",
            "primary_email_verified", "primary_linkedin_url", "source_provider", "confidence",
        ):
            picked[field] = old.get(field)
        picked["primary_email_verified"] = "verified"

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
            "site_search_version": prior_discovery.get("site_search_version") if (skip_site_crawl or info.get("web_only_refresh")) else 1,
            "headcount_claims": claims,
            **({"headcount_evidence": headcount_evidence} if headcount_evidence else {}),
            "company_linkedin_source": company_li_source if picked.get("company_linkedin_url") else None,
            **({"mail_provider": mail_provider or prior_discovery.get("mail_provider")} if (mail_provider or prior_discovery.get("mail_provider")) else {}),
            "mx_hosts": {h: v for h, v in email_host_mx_cache.items() if isinstance(v, bool)},
            "email_sources": {
                person["email"]: url
                for person in [*site_info.get("people", []), *candidates]
                if person.get("email") and (url := merged_email_sources.get(person["email"])
                    or person.get("source_url"))
            },
            "blocked_emails": sorted(blocked),
            "listing_bands": listing_bands, "site_bands": site_bands,
            "reported_bands": reported_bands, **bounds,
            **({"conflict_checked_at": now_iso} if headcount_source == "conflict" else {}),
            "free_headcount_statuses": {
                **{
                    k: v for k, v in (prior_discovery.get("free_headcount_statuses") or {}).items()
                    if v in {"ok", "not_found", "ambiguous"}
                },
                **(free_hc_info.get("source_statuses") or {}),
            },
            "web_discovery_statuses": (
                dict(web_info["statuses"]) if web_info.get("statuses")
                else dict(prior_discovery.get("web_discovery_statuses") or {})
            ),
            "cms_hints": list(site_info.get("cms_hints") or prior_discovery.get("cms_hints") or ()),
            "spa_payload_types": list(site_info.get("spa_payload_types") or prior_discovery.get("spa_payload_types") or ()),
            "checks": checks,
            **({"checks_at": checks_at} if checks_at else {}),
            "search_cursor": info.get("search_cursor", prior_discovery.get("search_cursor", 0)),
            "rediscovered_at": prior_discovery.get("rediscovered_at"),
            **({"rediscover_attempted_at": prior_discovery["rediscover_attempted_at"]} if prior_discovery.get("rediscover_attempted_at") else {}),
            "getprospect_checks": prior_discovery.get("getprospect_checks", []),
            "getprospect_misses": prior_discovery.get("getprospect_misses", {}),
            "getprospect_skipped": prior_discovery.get("getprospect_skipped", {}),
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
    llm_extractor=None,
    precomputed_llm_site=None,
):
    """Run free checks + JD consensus + Wikidata + credit-gated API waterfall."""
    ctx = _enrich_prepare(
        domain, info, skip_site_crawl=skip_site_crawl, session=session,
        skip_wikidata=skip_wikidata, precomputed_mx=precomputed_mx,
        precomputed_site=precomputed_site, precomputed_wikidata=precomputed_wikidata,
        jd_candidates=jd_candidates, precomputed_errors=precomputed_errors,
        refresh_days=refresh_days, now=now, llm_extractor=llm_extractor,
        precomputed_llm_site=precomputed_llm_site,
    )
    _enrich_verify(ctx, hunter)
    return _enrich_finalize(ctx, apollo, hunter, snov)


def group_jobs_by_domain(jobs, today=None):
    ref_today = today or date.today()
    cutoff_30d = (ref_today - timedelta(days=30)).isoformat()
    cutoff_new = (ref_today - timedelta(days=1)).isoformat()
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
                "has_new_job": False,
                "departments": set(),
                "company_description": set(), "job_description": set(), "openings": [],
                "listing_bands": set(), "job_titles": set(),
            },
        )
        pub = str(j.get("published_at") or "")[:10]
        if not pub or pub >= cutoff_30d:
            g["jobs_30d"] += 1
        if pub and pub >= cutoff_new:
            g["has_new_job"] = True
        if j.get("title"):
            g["job_titles"].add(j["title"].strip().casefold())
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


def _prepare_domain(info, existing):
    """Plan provider work only for the positions that still need a contact."""
    info["existing"] = existing or {}
    covered, names, titles, managers, job_leads = set(), Counter(), Counter(), [], []
    gaps, verified_titles = [], []
    pending = Counter()
    all_covered = True
    for job, jd in info["openings"]:
        if jd.get("restricted"):
            continue
        direct = [c for c in jd.get("candidates", []) if role_category(c["title"]) == "hiring_manager"]
        managers.extend(direct)
        job_leads.extend(
            c for c in jd.get("candidates", [])
            if c.get("provider") == "jd_direct" and str(c.get("title") or "").endswith(" (job listing)")
        )
        if direct:
            continue
        all_covered = False
        gaps.append((job, jd))
        if job.get("department"):
            pending[job["department"]] += 1
        names.update(jd.get("manager_names", []))
        titles.update(jd.get("reporting_titles", []))
    mx_hosts = (info["existing"].get("discovery") or {}).get("mx_hosts")
    mx_hosts = mx_hosts if isinstance(mx_hosts, dict) else {}
    ex_domain = (info["existing"].get("domain") or "").lower()
    blocked = set().union(*(jd.get("blocked_emails") or () for _, jd in info["openings"]))
    checks = (info["existing"].get("discovery") or {}).get("checks") or {}
    for c in company_candidates(info["existing"]):
        em = work_email(c.get("email"), info["existing"].get("domain"))
        if not em:
            continue
        em_host = em.partition("@")[2]
        host_mx = mx_hosts.get(em_host) if em_host != ex_domain and isinstance(mx_hosts.get(em_host), bool) else info["existing"].get("mx_valid")
        status = candidate_status(c, em_host, host_mx) if em_host != ex_domain and isinstance(mx_hosts.get(em_host), bool) else c.get("email_status")
        status = _norm_check_status(checks.get(em, status))
        if status == "verified" and c.get("name") and em not in blocked:
            verified_titles.append(c.get("title") or "")
        if em not in blocked and status in {"verified", "mx_valid"}:
            covered.update(d for d in pending if department_match(c.get("title"), [d]))
    info.update(
        uncovered=sum(n for d, n in pending.items() if d not in covered),
        blocked_emails=blocked,
        uncovered_dept_gaps=[(job, jd) for job, jd in gaps if job.get("department") and job["department"] not in covered],
        search_gaps=[(job, jd) for job, jd in gaps if job.get("department") and not any(
            department_match(t, [job["department"]]) and scope_match(t, job.get("location")) is True
            for t in verified_titles)],
        job_managers=managers, job_leads=job_leads, all_jobs_have_manager=all_covered,
        search_departments=[d for d, _ in pending.most_common() if d not in covered],
        manager_names=list(names), reporting_titles=[t for t, _ in titles.most_common()],
    )


def _has_verified_founder(company, info):
    disc = company.get("discovery") if isinstance(company.get("discovery"), dict) else {}
    checks = disc.get("checks") or {}
    mx_hosts = disc.get("mx_hosts") if isinstance(disc.get("mx_hosts"), dict) else {}
    comp_domain = (company.get("domain") or "").lower()
    blocked = set(info.get("blocked_emails") or ()) | set(disc.get("blocked_emails") or ())
    for c in company_candidates(company):
        if role_category(c.get("title")) != "founder":
            continue
        em = work_email(c.get("email"), comp_domain)
        if not em or em in blocked:
            continue
        em_host = em.partition("@")[2]
        host_mx = mx_hosts.get(em_host) if em_host != comp_domain and isinstance(mx_hosts.get(em_host), bool) else company.get("mx_valid")
        status = candidate_status(c, em_host, host_mx) if em_host != comp_domain and isinstance(mx_hosts.get(em_host), bool) else c.get("email_status")
        if _norm_check_status(checks.get(em, status)) == "verified":
            return True
    return False


def _gap_domains(groups, now=None):
    """Prefer the least recently searched employers, then the most uncovered openings."""
    candidates = []
    for domain, info in groups.items():
        company = info["existing"]
        disc = company.get("discovery") or {}
        stamp = disc.get("rediscovered_at") or ""
        sort_stamp = max(stamp, disc.get("rediscover_attempted_at") or "")
        if company.get("manual_override") or not any(not jd.get("restricted") for _, jd in info["openings"]):
            continue
        gaps = len(info["search_gaps"])
        if now and (not gaps or company_size(company)[1] != "hiring_manager" or _is_recent_iso(stamp, 1, now)):
            continue
        if not now and company_size(company)[1] == "founder" and _has_verified_founder(company, info):
            continue
        if gaps or not company.get("source_provider"):
            candidates.append((sort_stamp, -gaps, domain))
    return [(domain, groups[domain]) for _, _, domain in sorted(candidates)]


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
    decision["department"] = job.get("department")
    decision["listing_id"] = job.get("id")
    jd["outreach"] = decision
    return {k: v for k, v in jd.items() if k not in {"candidates", "restricted", "manager_names", "reporting_titles", "blocked_emails"}}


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
    skip_free_headcount=False,
    skip_web_discovery=False,
    skip_llm=False,
    llm_extractor=None,
    llm_max_calls=50,
    only_missing_headcount=False,
    only_missing_contacts=False,
    csv_out="",
    job_csv_out="",
    email_csv_out="",
    priority_csv_out="",
    priority_gaps_csv_out="",
    summary_out="",
    max_workers=DEFAULT_MAX_WORKERS,
    runtime_budget_sec=DEFAULT_RUN_BUDGET_SEC,
    db=None,
    getprospect=None,
    rediscover=False,
    llm_only=False,
    usage=None,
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
    jobs = [{**j, "department": job_department(j)} for j in _dedupe_job_rows(jobs)]
    groups, skipped_no_domain = group_jobs_by_domain(jobs, today=today)
    descs_map = _normalize_raw_descs(raw_descs)
    existing_map = dict(_normalize_existing(existing))
    invalidated = set()
    # Old text counts and JSON-LD/Snov ranges may be fabricated midpoints.
    # Invalidate even for deferred jobs. Manual overrides remain authoritative.
    for domain, row in existing_map.items():
        if (not row.get("manual_override") and row.get("headcount_source") in
                {"site_text", "company_description", "job_description", "jsonld", "snov", "wikidata"}
                and "headcount_claims" not in (row.get("discovery") or {})):
            invalidated.add(domain)
            existing_map[domain] = {**row, "employee_count": None, "headcount_source": None,
                                    "enriched_at": None}

    # A provider claiming a tiny staff for a board with more distinct roles
    # than employees needs corroboration. Never treat vacancy counts as staff.
    for domain, info in groups.items():
        row = existing_map.get(domain, {})
        count = _parse_int_count(row.get("employee_count"))
        prior_discovery = row.get("discovery") if isinstance(row.get("discovery"), dict) else {}
        prior_fh = prior_discovery.get("free_headcount_statuses") or {}
        fh_resolved = any(v in {"ok", "not_found", "ambiguous"} for v in prior_fh.values())
        if (not row.get("manual_override") and row.get("headcount_source") == "apollo" and count
                and ((count <= 2 and not skip_free_headcount and not fh_resolved)
                     or (count < 30 and len(info["job_titles"]) > count))):
            invalidated.add(domain)
            existing_map[domain] = {**row, "employee_count": None, "headcount_source": None,
                                    "enriched_at": None}

    if llm_extractor is None and not skip_llm and not getprospect:
        try:
            llm_extractor = build_extractor(env=os.environ, max_calls=llm_max_calls)
        except Exception:
            llm_extractor = None
    active_llm = llm_extractor if (not skip_llm and llm_extractor is not None and getattr(llm_extractor, "enabled", False)) else None

    # Step 1: JD-first free extraction for all live jobs. Defer LLM calls until
    # after Step 2 so llm_site on missing-headcount domains is never starved.
    jd_rows = []
    cached_jds = []
    llm_cache = defaultdict(dict)
    llm_changed = set()
    def signature(kind, dom, raw, title="", url=""):
        norm_raw = re.sub(r"\s+", " ", str(raw or "")).strip()
        norm_title = re.sub(r"\s+", " ", str(title or "")).strip().casefold()
        text = json.dumps([PROMPT_VERSION, kind, dom, norm_raw, norm_title], ensure_ascii=False)
        return hashlib.sha256(text.encode()).hexdigest()

    def remember(dom, key, result):
        if isinstance(result, dict) and result.get("status") in ("ok", "cached"):
            llm_cache[dom][key] = result
            llm_changed.add(dom)

    ambiguous_jd_items = []
    contactless_jd_items = []
    for j in jobs:
        raw = descs_map.get((j.get("source_table"), j.get("job_id")), "")
        dom = company_domain(j.get("company_website")) or None
        extracted = extract_jd_contacts(raw, comp_domain=dom or "")
        raw_text = _html_to_text_and_links(raw)[0]

        comp_desc = str(j.get("company_description") or "")
        if "<" in comp_desc and ">" in comp_desc:
            comp_desc = _html_to_text_and_links(comp_desc)[0]
        comp_restricted = bool(_RESTRICTED_RE.search(comp_desc))
        row_data = extracted or {
            "contact_name": None, "contact_email": None, "contact_linkedin_url": None,
            "hiring_clue": None, "emails": [], "linkedin_urls": [],
        }
        jd_row = {
            "source_table": j["source_table"],
            "job_id": j["job_id"],
            "domain": dom,
            "updated_at": now.isoformat(),
            **row_data,
            "restricted": bool(row_data.get("restricted") or comp_restricted),
        }
        jd_rows.append(jd_row)

        fingerprint = signature("jd", dom, raw, j.get("title"), j.get("job_url"))
        prior_llm = ((existing_map.get(dom) or {}).get("discovery") or {}).get("llm_cache") or {}
        if dom and raw_text and not jd_row["restricted"] and fingerprint in prior_llm:
            llm_cache[dom][fingerprint] = prior_llm[fingerprint]
            cached_jds.append((dom, j, jd_row, prior_llm[fingerprint]))
        elif active_llm is not None and dom and raw_text and not jd_row["restricted"]:
            cands = jd_row.get("candidates") or ()
            amb_em = next(
                (
                    _clean_email(c.get("email"))
                    for c in cands
                    if c.get("provider") == "jd_direct"
                    and _clean_email(c.get("email"))
                    and not is_generic_email(_clean_email(c.get("email")))
                    and role_category(c.get("title")) not in {"hr", "recruiter", "hiring_manager", "founder"}
                    and (c.get("title") == "Job contact" or str(c.get("title") or "").endswith(" (job listing)"))
                ),
                None,
            )
            if amb_em:
                ambiguous_jd_items.append((dom, amb_em, j, jd_row, raw))
            elif (not extracted or not extracted.get("contact_email")) and _STRICT_LLM_JD_RE.search(raw_text):
                contactless_jd_items.append((dom, j, jd_row, raw))

        if dom:
            groups[dom]["openings"].append((j, jd_row))
            groups[dom]["company_description"].update(_headcounts(comp_desc))
            groups[dom]["job_description"].update(_headcounts(raw_text))
            groups[dom]["listing_bands"].update(_size_bands(raw_text))
            groups[dom]["listing_bands"].update(_size_bands(comp_desc))

    for info in groups.values():
        link_listing_contacts(info["openings"])
    jd_by_domain = founders_by_domain(jd_rows)
    for dom, info in groups.items():
        # Share current founder evidence even when domain discovery is cached.
        if jd_by_domain.get(dom):
            founders = {person["email"]: person for person in jd_by_domain[dom]}
            for _, jd in info["openings"]:
                jd.setdefault("candidates", []).extend(founders.values())
        _prepare_domain(info, existing_map.get(dom))

    apollo_enabled = bool(
        apollo and not getattr(apollo, "disabled", False)
        and (getattr(apollo, "tracker", None) is None or apollo.tracker.can_spend("apollo"))
    )
    paid_enabled = any(
        p and not getattr(p, "disabled", False)
        and (getattr(p, "tracker", None) is None or p.tracker.can_spend(p.name, 2 if p.name == "snov" else 1))
        for p in (apollo, hunter, snov)
    )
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
            refresh_site_search=not skip_site_crawl,
        )
    ]
    if rediscover:
        todo = _gap_domains(groups)
        for _, info in todo:
            info["rediscover"] = True
    elif (usage and not any((dry_run, skip_web_discovery, limit, only_missing_contacts,
                             only_missing_headcount, getprospect, llm_only))):
        # Revisit up to 15 cached companies on each full run, sharing the existing web budget.
        scheduled = {dom for dom, _ in todo}
        for dom, info in _gap_domains(groups, now=now):
            if dom in scheduled:
                continue
            info["rediscover"] = True
            info["web_only_refresh"] = True
            todo.append((dom, info))
            if len(todo) - len(scheduled) >= 15:
                break
    if getprospect or llm_only:
        todo = []  # Dedicated backfill uses the existing live company cache.
    skipped_fresh = len(groups) - len(todo)
    if limit and limit > 0:
        todo = todo[:limit]

    workers = max(1, min(int(max_workers or DEFAULT_MAX_WORKERS), 12))
    free_results = {}
    budget_stopped = False
    deferred_domains = 0
    sec_tickers_cache = {}
    sec_cache_lock = threading.Lock()
    free_hc_state = {}
    free_hc_lock = threading.Lock()
    web_state = {"blocked_providers": set(), "search_budget": SearchBudget(usage)}
    web_cache = {}
    web_lock = threading.Lock()

    def _call_free(dom, info):
        return _fetch_free_signals(
            dom,
            info,
            skip_site_crawl,
            skip_wikidata,
            skip_free_headcount=skip_free_headcount,
            skip_web_discovery=skip_web_discovery,
            sec_tickers_cache=sec_tickers_cache,
            sec_cache_lock=sec_cache_lock,
            free_hc_state=free_hc_state,
            free_hc_lock=free_hc_lock,
            web_state=web_state,
            web_cache=web_cache,
            web_lock=web_lock,
            run_deadline=run_deadline,
        )

    if todo:
        if workers == 1 or len(todo) == 1:
            for idx, (dom, info) in enumerate(todo):
                if run_deadline is not None and time.monotonic() >= run_deadline:
                    budget_stopped = True
                    deferred_domains = len(todo) - idx
                    print(f"::warning::Soft runtime budget reached; deferring {deferred_domains} remaining domains")
                    break
                free_results[dom] = _call_free(dom, info)
        else:
            free_results, budget_stopped = _run_free_checks_parallel(todo, _call_free, workers, run_deadline)
            if budget_stopped:
                deferred_domains = len(todo) - len(free_results)
                print(f"::warning::Soft runtime budget reached during free checks; deferring {deferred_domains} domains")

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
    web_people_hits = 0
    # Step 2.5: Prioritize active_llm budget across (a) llm_site for unresolved headcount,
    # (b) ambiguous job_lead/Job contact JDs with published non-recruiter work emails on known-size
    # domains (deduped by email, max 2/domain), (c) llm_site for remaining missing-contact domains,
    # and (d) strict-trigger contact-less JDs round-robin 1/domain.
    ready_todo = [(dom, info) for dom, info in todo if dom in free_results]
    llm_site_cache = {}
    llm_jd_touched = set()
    if active_llm is not None or cached_jds:
        llm_deadline = time.monotonic() + LLM_STEP_BUDGET_SEC
        if run_deadline is not None:
            rem = max(0.0, run_deadline - time.monotonic())
            llm_deadline = min(llm_deadline, time.monotonic() + max(0.0, rem - min(300.0, rem * 0.5)))

        def _llm_budget_left():
            if active_llm is None:
                return False
            b = getattr(active_llm, "budget", None)
            return b.can_call() if (b is not None and hasattr(b, "can_call")) else True

        def _has_any_hc(dom, info):
            if dom in free_results:
                _, _, s_info, w_info, _ = free_results[dom]
                f_info = s_info.get("free_headcount") or {}
                if (s_info.get("headcount_claims") or _parse_int_count(s_info.get("employee_count"))
                        or s_info.get("size_bands") or _parse_int_count(w_info.get("employee_count"))
                        or w_info.get("size_bands") or f_info.get("headcount_claims") or f_info.get("size_bands")):
                    return True
            if dom in llm_site_cache and (llm_site_cache[dom].get("headcount_claims") or llm_site_cache[dom].get("size_bands")):
                return True
            if info.get("company_description") or info.get("job_description") or info.get("listing_bands"):
                return True
            return company_size(existing_map.get(dom) or {})[1] != "unknown"

        def _merge_llm_jd(dom, j, jd_row, llm_jd):
            if not isinstance(llm_jd, dict):
                return
            changed = False
            if not j.get("department") and llm_jd.get("department_hint"):
                j["department"] = llm_jd["department_hint"]
                groups[dom]["departments"].add(j["department"])
                changed = True
            if llm_jd.get("headcount_claims"):
                groups[dom].setdefault("llm_headcount_claims", defaultdict(list))["llm_jd"].extend(
                    llm_jd["headcount_claims"]
                )
                changed = True
            if llm_jd.get("claims"):
                groups[dom].setdefault("llm_headcount_evidence", []).extend(llm_jd["claims"])
                changed = True
            if llm_jd.get("size_bands"):
                groups[dom]["listing_bands"].update(
                    (int(b[0]), int(b[1])) for b in llm_jd["size_bands"]
                    if isinstance(b, (list, tuple)) and len(b) == 2
                )
                changed = True
            llm_cands = list(llm_jd.get("people") or ())
            llm_excl = list(llm_jd.get("excluded_people") or ())
            if llm_cands or llm_excl:
                strong_roles = {"hiring_manager", "founder", "hr", "recruiter"}
                existing_cands = list(jd_row.get("candidates") or ())
                existing_roles_by_em = defaultdict(set)
                for c in existing_cands:
                    if cem := _clean_email(c.get("email")):
                        existing_roles_by_em[cem].add(role_category(c.get("title")))
                for cand in llm_cands:
                    cand_role = role_category(cand.get("title"))
                    if cand_role in {"hr", "recruiter"}:
                        llm_excl.append(cand)
                        continue
                    em = _clean_email(cand.get("email"))
                    if em and em in existing_roles_by_em:
                        if existing_roles_by_em[em] & strong_roles or cand_role not in {"hiring_manager", "founder"}:
                            continue
                    existing_cands.append(cand)
                    changed = True
                    if em:
                        existing_roles_by_em[em].add(cand_role)
                        jd_row["emails"] = list(dict.fromkeys([*(jd_row.get("emails") or ()), em]))
                excl_emails = {
                    em for ep in llm_excl if isinstance(ep, dict) and (em := _clean_email(ep.get("email")))
                }
                if excl_emails:
                    jd_row["blocked_emails"] = set(jd_row.get("blocked_emails") or ()) | excl_emails
                    changed = True
                jd_row["candidates"] = existing_cands
            if changed:
                llm_jd_touched.add(dom)

        for cached in cached_jds:
            _merge_llm_jd(*cached)

        ready_by_vol = sorted(
            ready_todo, key=lambda pair: (0 if _is_new_priority_domain(pair[1]) else 1, -pair[1]["jobs_30d"], pair[0])
        )
        llm_site_done = set()

        def _try_llm_site(dom, info):
            if info.get("web_only_refresh") or dom in llm_site_done or not _llm_budget_left():
                return
            if time.monotonic() >= llm_deadline:
                return
            _, _, s_info, _, _ = free_results[dom]
            sample = s_info.get("site_text_sample") or ""
            if not sample:
                return
            llm_site_done.add(dom)
            key = signature("site", dom, sample, url=info.get("company_website"))
            prior = (info["existing"].get("discovery") or {}).get("llm_cache") or {}
            if key in prior:
                llm_site_cache[dom] = llm_cache[dom][key] = prior[key]
                return
            try:
                res = extract_with_llm(
                    sample, kind="site", domain=dom,
                    company_name=info.get("company_name", ""),
                    source_url=info.get("company_website"),
                    client=active_llm,
                )
            except Exception:
                res = None
            if isinstance(res, dict):
                remember(dom, key, res)
                llm_site_cache[dom] = res

        # (a) llm_site for unresolved headcount domains first.
        for dom, info in ready_by_vol:
            if not _has_any_hc(dom, info):
                _try_llm_site(dom, info)

        # (b) Known-size ambiguous job_lead / Job contact JDs with published email (deduped, max 2/domain).
        amb_seen_email = set()
        amb_per_dom = Counter()
        for dom, amb_em, j, jd_row, raw in sorted(
            ambiguous_jd_items,
            key=lambda item: (0 if _is_new_priority_domain(groups[item[0]]) else 1, -groups[item[0]]["jobs_30d"], item[0]),
        ):
            if not _llm_budget_left() or time.monotonic() >= llm_deadline:
                break
            if (dom, amb_em) in amb_seen_email or amb_per_dom[dom] >= 2:
                continue
            if not _has_any_hc(dom, groups[dom]):
                continue
            amb_seen_email.add((dom, amb_em))
            amb_per_dom[dom] += 1
            try:
                res = extract_with_llm(
                    raw, kind="jd", domain=dom,
                    company_name=j.get("company_name") or "",
                    job_title=j.get("title") or "",
                    source_url=j.get("job_url"),
                    client=active_llm,
                )
            except Exception:
                res = None
            remember(dom, signature("jd", dom, raw, j.get("title"), j.get("job_url")), res)
            _merge_llm_jd(dom, j, jd_row, res)

        # (c) llm_site for remaining missing-contact domains.
        for dom, info in ready_by_vol:
            if dom in llm_site_done:
                continue
            _, _, s_info, w_info, _ = free_results[dom]
            f_info = s_info.get("free_headcount") or {}
            prov_role = _provisional_target_role(info, s_info, w_info, f_info)
            if not _has_free_target_email(dom, info, s_info, w_info, prov_role) and not (s_info.get("web_discovery") or {}).get("people"):
                _try_llm_site(dom, info)

        # (d) Strict-trigger contact-less JDs, round-robin 1/domain by volume.
        cl_by_dom = defaultdict(list)
        for dom, j, jd_row, raw in contactless_jd_items:
            cl_by_dom[dom].append((j, jd_row, raw))
        dom_order = sorted(
            cl_by_dom, key=lambda d: (0 if _is_new_priority_domain(groups[d]) else 1, -groups[d]["jobs_30d"], d)
        )
        round_idx = 0
        while dom_order and _llm_budget_left() and time.monotonic() < llm_deadline:
            next_order = []
            for dom in dom_order:
                if not _llm_budget_left() or time.monotonic() >= llm_deadline:
                    break
                items = cl_by_dom[dom]
                if round_idx < len(items):
                    j, jd_row, raw = items[round_idx]
                    try:
                        res = extract_with_llm(
                            raw, kind="jd", domain=dom,
                            company_name=j.get("company_name") or "",
                            job_title=j.get("title") or "",
                            source_url=j.get("job_url"),
                            client=active_llm,
                        )
                    except Exception:
                        res = None
                    remember(dom, signature("jd", dom, raw, j.get("title"), j.get("job_url")), res)
                    _merge_llm_jd(dom, j, jd_row, res)
                if round_idx + 1 < len(items):
                    next_order.append(dom)
            dom_order = next_order
            round_idx += 1

        if llm_jd_touched:
            for dom in llm_jd_touched:
                for _, jd_open in groups[dom]["openings"]:
                    if jd_open.get("candidates"):
                        jd_open["candidates"] = [
                            c for c in jd_open["candidates"] if c.get("provider") != "jd_named_manager"
                        ]
                link_listing_contacts(groups[dom]["openings"])
            jd_by_domain = founders_by_domain(jd_rows)
            for dom in llm_jd_touched:
                info = groups[dom]
                if jd_by_domain.get(dom):
                    founders = {person["email"]: person for person in jd_by_domain[dom]}
                    for _, jd in info["openings"]:
                        existing_f = {c.get("email") for c in jd.get("candidates") or ()}
                        jd.setdefault("candidates", []).extend(
                            p for em, p in founders.items() if em not in existing_f
                        )
                _prepare_domain(info, existing_map.get(dom))

    # Step 3a: Prepare contexts + run cheap Hunter email-verifier across all ready domains
    # before Step 3b spends credits on Apollo / Hunter domain-search / Snov.
    prepared_ctxs = []
    for dom, info in ready_todo:
        if run_deadline is not None and time.monotonic() >= run_deadline:
            budget_stopped = True
            deferred_domains = len(todo) - len(prepared_ctxs)
            print(f"::warning::Soft runtime budget reached; deferring {deferred_domains} remaining domains")
            break
        mx_valid, mail_provider, site_info, wikidata_info, free_errors = free_results[dom]
        if mail_provider:
            mail_providers[mail_provider] += 1
        if wikidata_info.get("qid"):
            wikidata_hits += 1
        if site_info.get("spa_likely"):
            spa_detected += 1
        web_disc = site_info.get("web_discovery") or {}
        if web_disc.get("people") or web_disc.get("emails"):
            web_people_hits += 1
        ctx = _enrich_prepare(
            dom,
            info,
            skip_site_crawl=skip_site_crawl,
            skip_wikidata=skip_wikidata,
            precomputed_mx=(mx_valid, mail_provider),
            precomputed_site=site_info,
            precomputed_wikidata=wikidata_info,
            jd_candidates=jd_by_domain.get(dom, []),
            precomputed_errors=free_errors,
            refresh_days=refresh_days,
            now=now,
            llm_extractor=None,
            precomputed_llm_site=llm_site_cache.get(dom),
        )
        _enrich_verify(ctx, None if info.get("web_only_refresh") else hunter)
        prepared_ctxs.append((dom, info, ctx))

    # Step 3b: Sequential paid discovery + incremental DB flush per domain.
    # Reserve Apollo organizations/enrich budget for unresolved domains before people/match runs.
    if apollo and not getattr(apollo, "disabled", False) and hasattr(apollo, "set_org_enrich_reserve"):
        missing_hc_todo = sum(
            1 for _, inf, ctx in prepared_ctxs
            if not inf.get("web_only_refresh")
            and ctx.get("target_role") == "unknown"
            and ctx.get("headcount_source") != "conflict"
            and ctx.get("mx_valid") is not False
        )
        apollo.set_org_enrich_reserve(missing_hc_todo)
    # If the deadline hits mid-run, still persist any ctx that gained paid Hunter verdicts in 3a.
    for dom, info, ctx in prepared_ctxs:
        timed_out = run_deadline is not None and time.monotonic() >= run_deadline
        if timed_out and not ctx.get("verified_this_run"):
            if not budget_stopped:
                budget_stopped = True
                deferred_domains = len(todo) - len(results) - len(failed_domains)
                print(f"::warning::Soft runtime budget reached; deferring {deferred_domains} remaining domains")
            continue
        if timed_out and not budget_stopped:
            budget_stopped = True
            deferred_domains = len(todo) - len(results) - len(failed_domains)
            print("::warning::Soft runtime budget reached; flushing remaining verified checks")
        free_only = timed_out or info.get("web_only_refresh")
        row = _enrich_finalize(ctx, None, None, None) if free_only else _enrich_finalize(ctx, apollo, hunter, snov)
        previous_cache = (info["existing"].get("discovery") or {}).get("llm_cache") or {}
        if previous_cache or llm_cache.get(dom):
            row["discovery"]["llm_cache"] = _cap_llm_cache(previous_cache, llm_cache.get(dom))
        if info.get("rediscover") and not timed_out:
            row["discovery"]["rediscover_attempted_at"] = now.isoformat()
            if not info.get("web_search_empty"):
                row["discovery"]["rediscovered_at"] = now.isoformat()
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

    if db is not None and not dry_run:
        for dom in llm_changed - {r["domain"] for r in results} - failed_domains - invalidated:
            old = companies.get(dom)
            if not old or old.get("manual_override"):
                continue
            disc = dict(old.get("discovery") or {})
            disc["llm_cache"] = _cap_llm_cache(disc.get("llm_cache"), llm_cache[dom])
            try:
                # Omit updated_at so cache-only updates never invalidate v_job_outreach_contacts joins.
                companies[dom] = _save_company(db, {"domain": dom, "discovery": disc}, old)
            except Exception:
                failed_domains.add(dom)
    changed = set()
    if getprospect and db is not None and not dry_run:
        changed = backfill(
            getprospect, groups, companies, failed_domains | invalidated,
            lambda patch, old: _save_company(db, patch, old), run_deadline,
        )
        for domain in changed:
            for _, jd in groups[domain]["openings"]:
                saved_job_keys.discard((jd["source_table"], jd["job_id"]))
        results = [companies[r["domain"]] if r["domain"] in changed else r for r in results]

    # Recompute cached jobs, but leave saved decisions intact when a required
    # headcount refresh was deferred by the domain or runtime limit.
    remaining_payloads = []
    jd_meta = {}
    for job, jd in zip(jobs, jd_rows):
        company = companies.get(jd["domain"], {})
        payload = _finalize_job_row(job, jd, company)
        key = (jd["source_table"], jd["job_id"])
        jd_meta[key] = (bool(jd.get("restricted")), list(jd.get("candidates") or ()))
        jd.pop("candidates", None)
        jd.pop("blocked_emails", None)
        jd.pop("restricted", None)
        jd.pop("manager_names", None)
        jd.pop("reporting_titles", None)
        if llm_only and jd["domain"] not in llm_changed:
            continue
        if getprospect and jd["domain"] not in changed:
            continue
        if key not in saved_job_keys and jd["domain"] not in failed_domains and jd["domain"] not in invalidated:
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
    job_rows = []
    primary_rows = []
    for job, jd in zip(jobs, jd_rows):
        row = job_export(job, jd, companies.get(jd["domain"], {}))
        primary_rows.append(row)
        job_rows.append(row)
        for index, contact in enumerate(row.pop("additional_contacts", []), 2):
            job_rows.append({**row, **contact, "contact_index": index})
    annotate_queue(job_rows)
    recipients = list(recipient_rows(job_rows))
    matched_jobs = sum(bool(r["primary_email"]) for r in primary_rows)
    priority_rows = build_priority_queue(job_rows)
    gap_rows = build_company_dept_gaps(job_rows)
    if csv_out:
        write_csv(active, csv_out)
    if job_csv_out:
        write_csv(job_rows, job_csv_out, JOB_FIELDS)
    if email_csv_out:
        write_csv(recipients, email_csv_out, EMAIL_FIELDS)
    if priority_csv_out:
        write_priority_csv(priority_rows, priority_csv_out)
    if priority_gaps_csv_out:
        write_priority_gaps_csv(gap_rows, priority_gaps_csv_out)

    direct_types = {"founder_or_exec", "hiring_manager_jd", "recruiting_hr", "direct_named"}
    _status_rank = {"verified": 4, "mx_valid": 3, "unverified": 2, "unknown": 1, "invalid": 0}
    review_email_status = {}
    restricted_review_emails = set()
    for r in job_rows:
        rem = r.get("review_email")
        if not rem:
            continue
        if r.get("restricted") or r.get("recipient_restricted"):
            restricted_review_emails.add(rem)
        st = r.get("primary_email_verified") or "unknown"
        prev = review_email_status.get(rem)
        if prev is None or _status_rank.get(st, 0) > _status_rank.get(prev, 0):
            review_email_status[rem] = st

    # Zero-PII diagnostic funnels explaining JD-email drops, headcount misses, and source statuses.
    jd_email_funnel = Counter()
    jd_drops = Counter()
    for jd, pr in zip(jd_rows, primary_rows):
        em = _clean_email(jd.get("contact_email"))
        if not em:
            continue
        out = jd["outreach"]
        comp = companies.get(jd["domain"], {})
        ms = out.get("match_status") or ""
        key = (jd["source_table"], jd["job_id"])
        is_restricted, saved_cands = jd_meta.get(key, (False, ()))
        if is_restricted or pr.get("recipient_restricted"):
            jd_email_funnel["restricted"] += 1
        elif _clean_email(out.get("primary_email")) == em:
            st = out.get("primary_email_verified") or "unknown"
            jd_email_funnel["matched_verified" if st == "verified" else ("matched_mx_valid" if st == "mx_valid" else "matched_other")] += 1
        elif comp.get("headcount_source") == "conflict":
            jd_email_funnel["headcount_conflict"] += 1
        elif ms == "missing_headcount" or out.get("target_role") == "unknown":
            jd_email_funnel["missing_headcount"] += 1
        elif comp.get("mx_valid") is False:
            jd_email_funnel["invalid_mx"] += 1
        elif ms == "job_lead":
            jd_email_funnel["job_lead"] += 1
        elif ms == "department_lead":
            jd_email_funnel["department_lead"] += 1
        elif is_generic_email(em):
            jd_email_funnel["generic_inbox"] += 1
        elif any(_clean_email(c.get("email")) == em and role_category(c.get("title")) in {"recruiter", "hr"} for c in saved_cands):
            jd_email_funnel["recruiter_or_hr"] += 1
        elif out.get("review_email"):
            jd_email_funnel["role_unconfirmed"] += 1
        else:
            jd_email_funnel["other_dropped"] += 1
            disc = comp.get("discovery") or {}
            if em in (disc.get("blocked_emails") or []):
                reason = "blocked"
            elif not work_email(em, jd.get("domain")):
                reason = "non_work_or_domain_mismatch"
            elif (disc.get("checks") or {}).get(em) in ("invalid", "bounced", "undeliverable"):
                reason = "invalid_mailbox"
            elif any(c.get("primary_email") == em or c.get("review_email") == em for c in out.get("additional_contacts", [])):
                reason = "secondary_contact"
            elif not any(_clean_email(c.get("email")) == em for c in saved_cands):
                reason = "no_named_candidate"
            elif out.get("target_role") == "founder":
                reason = "founder_evidence_missing"
            elif out.get("primary_email"):
                reason = "another_contact_selected"
            else:
                reason = "no_job_or_department_match"
            jd_drops[reason] += 1

    headcount_miss_reasons = Counter()
    free_hc_status_counts = Counter()
    web_disc_status_counts = Counter()
    free_hc_hits_by_source = Counter()
    web_disc_hits_by_source = Counter()
    for r in results:
        disc = r.get("discovery") or {}
        f_st = disc.get("free_headcount_statuses") or {}
        w_st = disc.get("web_discovery_statuses") or {}
        for k, v in f_st.items():
            free_hc_status_counts[f"{k}:{v}"] += 1
            if v == "ok":
                free_hc_hits_by_source[k] += 1
        for k, v in w_st.items():
            web_disc_status_counts[f"{k}:{v}"] += 1
            if v == "ok":
                web_disc_hits_by_source[k] += 1
        if r.get("headcount_source"):
            continue
        all_b = [*(disc.get("site_bands") or ()), *(disc.get("listing_bands") or ()), *(disc.get("reported_bands") or ())]
        if any(len(b) == 2 and b[0] < 30 <= b[1] for b in all_b):
            headcount_miss_reasons["crossing_30_band"] += 1
        elif "crawl:" in (r.get("last_error") or ""):
            headcount_miss_reasons["crawl_error"] += 1
        elif not f_st and not (disc.get("headcount_claims") or {}) and not all_b:
            headcount_miss_reasons["no_signals"] += 1
        elif any(v in {"rate_limited", "blocked"} for v in f_st.values()):
            headcount_miss_reasons["free_hc_rate_limited"] += 1
        elif any(v == "ambiguous" for v in f_st.values()):
            headcount_miss_reasons["free_hc_ambiguous"] += 1
        elif any(v == "not_found" for v in f_st.values()):
            headcount_miss_reasons["free_hc_not_found"] += 1
        else:
            headcount_miss_reasons["free_hc_skipped_or_error"] += 1

    raw_ap_outcomes = getattr(apollo, "outcomes", None)
    apollo_outcomes = dict(raw_ap_outcomes) if isinstance(raw_ap_outcomes, dict) else {}
    raw_ap_unbilled = getattr(apollo, "unbilled_or_failed_calls", 0)
    apollo_unbilled = raw_ap_unbilled if isinstance(raw_ap_unbilled, int) and not isinstance(raw_ap_unbilled, bool) else 0
    apollo_non_200 = {k: v for k, v in apollo_outcomes.items() if k.startswith("http_") or k in {"timeout", "error"}}
    if apollo_non_200:
        print(
            f"::warning::Apollo non-200/error outcomes: {json.dumps(apollo_non_200, sort_keys=True)} "
            f"(unbilled_or_failed_calls={apollo_unbilled})"
        )
    raw_hu_errors = getattr(hunter, "errors", None)
    hunter_errors = dict(raw_hu_errors) if isinstance(raw_hu_errors, dict) else {}
    raw_sn_errors = getattr(snov, "errors", None)
    snov_errors = dict(raw_sn_errors) if isinstance(raw_sn_errors, dict) else {}
    raw_hu_account = getattr(hunter, "account_info", None)
    hunter_account = dict(raw_hu_account) if isinstance(raw_hu_account, dict) else {}

    cutoff_new = (today - timedelta(days=1)).isoformat()
    new_pairs = [
        (job, jd, pr) for job, jd, pr in zip(jobs, jd_rows, primary_rows)
        if str(job.get("published_at") or "")[:10] >= cutoff_new
    ]
    new_total = len(new_pairs)
    new_no_jc = sum(
        1 for job, _, pr in new_pairs
        if not pr.get("match_status") or company_domain(job.get("company_website")) in failed_domains
    )
    new_target_ver = new_review_ver = 0
    new_miss = Counter({"missing_headcount": 0, "missing_contact": 0, "restricted": 0})
    for _, jd, pr in new_pairs:
        is_rest = bool(pr.get("restricted") or pr.get("recipient_restricted"))
        if is_rest:
            new_miss["restricted"] += 1
            continue
        if pr.get("primary_email") and pr.get("primary_email_verified") == "verified":
            new_target_ver += 1
        elif (
            (pr.get("review_email") and pr.get("primary_email_verified") == "verified")
            or any(
                ac.get("review_email") and ac.get("primary_email_verified") == "verified"
                for ac in (jd["outreach"].get("additional_contacts") or ())
            )
        ):
            new_review_ver += 1
        elif pr.get("match_status") == "missing_headcount" or pr.get("target_role") == "unknown":
            new_miss["missing_headcount"] += 1
        else:
            new_miss["missing_contact"] += 1
    new_ver_total = new_target_ver + new_review_ver

    verified_added = Counter()
    paid_prov_names = {"apollo", "hunter", "snov", "getprospect"}
    for r in results:
        old = existing_map.get(r["domain"]) or {}
        old_checks = (old.get("discovery") or {}).get("checks") or {}
        old_verified = set()
        if (oe := _clean_email(old.get("primary_email"))) and _norm_check_status(old_checks.get(oe, old.get("primary_email_verified"))) == "verified":
            old_verified.add(oe)
        for oc in company_candidates(old):
            if (oe := _clean_email(oc.get("email"))) and _norm_check_status(old_checks.get(oe, oc.get("email_status"))) == "verified":
                old_verified.add(oe)
        new_checks = (r.get("discovery") or {}).get("checks") or {}
        seen_em = set()
        entries = list(company_candidates(r))
        if r.get("primary_email"):
            entries.insert(0, {
                "email": r.get("primary_email"),
                "email_status": r.get("primary_email_verified"),
                "provider": r.get("source_provider"),
            })
        for c in entries:
            em = _clean_email(c.get("email"))
            if not em or em in seen_em or em in old_verified:
                continue
            if _norm_check_status(new_checks.get(em, c.get("email_status"))) != "verified":
                continue
            seen_em.add(em)
            prov = str(c.get("provider") or "free").lower()
            verified_added[prov if prov in paid_prov_names else "free"] += 1

    provider_yield_delta = {
        "apollo": {
            "credits_or_attempts": round(tracker.run_spend.get("apollo", 0.0), 2) if tracker else 0.0,
            "verified_emails_added": verified_added.get("apollo", 0),
            "http_errors_by_code": apollo_non_200,
        },
        "hunter": {
            "credits_or_attempts": round(tracker.run_spend.get("hunter", 0.0), 2) if tracker else 0.0,
            "verified_emails_added": verified_added.get("hunter", 0),
            "http_errors_by_code": hunter_errors,
        },
        "snov": {
            "credits_or_attempts": round(tracker.run_spend.get("snov", 0.0), 2) if tracker else 0.0,
            "verified_emails_added": verified_added.get("snov", 0),
            "http_errors_by_code": snov_errors,
        },
    }
    if getprospect or verified_added.get("getprospect"):
        provider_yield_delta["getprospect"] = {
            "credits_or_attempts": sum((usage.attempts.get(k, 0) if usage else 0) for k in ("getprospect_find", "getprospect_verify")),
            "verified_emails_added": verified_added.get("getprospect", 0),
            "http_errors_by_code": {},
        }
    if verified_added.get("free"):
        provider_yield_delta["free"] = {
            "credits_or_attempts": 0,
            "verified_emails_added": verified_added["free"],
            "http_errors_by_code": {},
        }
    for wk in ("tinysearch", "exa", "tavily"):
        if usage and usage.attempts.get(wk):
            provider_yield_delta[wk] = {
                "credits_or_attempts": usage.attempts[wk],
                "verified_emails_added": 0,
                "http_errors_by_code": {
                    k.split(":", 1)[1]: v for k, v in web_disc_status_counts.items()
                    if k.startswith(f"{wk}:") and k.split(":", 1)[1] not in {"ok", "no_results"}
                },
            }

    budget_health = {
        "apollo": {
            "remaining_local": round(tracker.remaining("apollo"), 2) if tracker else None,
            "unbilled_or_failed_calls": apollo_unbilled,
            "circuit_open": bool(getattr(apollo, "match_circuit_open", False)) if apollo and isinstance(getattr(apollo, "match_circuit_open", False), bool) else False,
            "outcomes": apollo_outcomes,
        },
        "hunter": {
            "remaining_local": round(tracker.remaining("hunter"), 2) if tracker else None,
            **(
                {
                    "real_remaining": hunter_account.get("remaining"),
                    "reset_date": hunter_account.get("reset_date"),
                    "account_ok": hunter_account.get("ok"),
                    "account_status": hunter_account.get("status"),
                    **({"searches_remaining": hunter_account["searches_remaining"]} if "searches_remaining" in hunter_account else {}),
                    **({"verifications_remaining": hunter_account["verifications_remaining"]} if "verifications_remaining" in hunter_account else {}),
                }
                if hunter_account else {}
            ),
        },
    }
    daily_feedback = {
        "new_jobs_24h": new_total,
        "new_jobs_no_jc": new_no_jc,
        "new_jobs_with_verified_email": {
            "total": new_ver_total,
            "target": new_target_ver,
            "review": new_review_ver,
        },
        "new_jobs_verified_pct": {
            "total": round(100.0 * new_ver_total / new_total, 1) if new_total else 0.0,
            "target": round(100.0 * new_target_ver / new_total, 1) if new_total else 0.0,
            "review": round(100.0 * new_review_ver / new_total, 1) if new_total else 0.0,
        },
        "new_jobs_miss_breakdown": dict(new_miss),
        "provider_yield_delta": provider_yield_delta,
        "budget_health": budget_health,
    }

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dry_run": bool(dry_run),
        "live_jobs": len(jobs),
        "unique_domains": len(groups),
        "skipped_no_domain": skipped_no_domain,
        "skipped_fresh_or_override": skipped_fresh,
        "jd_contacts_found": sum(bool(r["emails"] or r["linkedin_urls"] or r["hiring_clue"]) for r in jd_rows),
        "jobs_with_target_email": matched_jobs,
        "distinct_target_emails": len(recipients),
        "matched_by_role": dict(Counter(r["target_role"] for r in primary_rows if r["primary_email"])),
        "job_statuses": dict(Counter(r["match_status"] for r in primary_rows)),
        "job_queues": dict(Counter(r["queue"] for r in primary_rows)),
        "job_queues_expanded": dict(Counter(r["queue"] for r in job_rows)),
        "verified_unrestricted_emails": sum(r["queue"] == "verified" for r in recipients),
        "restricted_emails": sum(r["restricted"] for r in recipients),
        "restricted_jobs": sum(r["restricted"] for r in primary_rows),
        "restricted_review_emails": len(restricted_review_emails),
        "review_leads": sum(bool(r["review_email"]) for r in job_rows),
        "distinct_review_emails": len(review_email_status),
        "review_email_checks": dict(Counter(review_email_status.values())),
        "jobs_with_multiple_contacts": sum(bool(jd["outreach"].get("additional_contacts")) for jd in jd_rows),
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
        "spa_cms_hits": sum(1 for r in results if (r.get("discovery") or {}).get("spa_payload_types")),
        "free_headcount_hits": sum(
            1 for r in results
            if any(v == "ok" for v in ((r.get("discovery") or {}).get("free_headcount_statuses") or {}).values())
        ),
        "free_headcount_external_hits": sum(
            1 for r in results
            if any(
                k != "open_role_floor" and v == "ok"
                for k, v in ((r.get("discovery") or {}).get("free_headcount_statuses") or {}).items()
            )
        ),
        "free_headcount_hits_by_source": dict(free_hc_hits_by_source),
        "web_discovery_hits": sum(
            1 for r in results
            if any(v == "ok" for v in ((r.get("discovery") or {}).get("web_discovery_statuses") or {}).values())
        ),
        "web_discovery_people_hits": web_people_hits,
        "web_discovery_hits_by_source": dict(web_disc_hits_by_source),
        "reused_jds": len(cached_jds),
        "llm_extract_calls": (
            getattr(getattr(active_llm, "budget", None), "calls_made", 0)
            if active_llm is not None else 0
        ),
        "jd_email_funnel": dict(jd_email_funnel),
        "jd_drop_reasons": dict(jd_drops),
        "headcount_miss_reasons": dict(headcount_miss_reasons),
        "free_headcount_statuses": dict(free_hc_status_counts),
        "web_discovery_statuses": dict(web_disc_status_counts),
        "llm_status": dict(getattr(active_llm, "status_counts", {}) or {}) if active_llm is not None else {},
        "priority": priority_summary_metrics(priority_rows, gap_rows),
        "reserved_api_attempts": dict(usage.attempts) if usage else {},
        "usage_errors": sorted(usage.errors) if usage else [],
        "getprospect": dict(getprospect.stats) if getprospect else {},
        "hunter_verifications": sum(ctx.get("hunter_verify_calls", 0) for _, _, ctx in prepared_ctxs),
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
        "credits_by_endpoint": dict(tracker.run_spend_detail) if tracker else {},
        "apollo_outcomes": apollo_outcomes,
        "apollo_unbilled_or_failed_calls": apollo_unbilled,
        "daily_feedback": daily_feedback,
        "provider_status": dict(tracker.last_status) if tracker else {},
    }
    print(f"DAILY_FEEDBACK_JSON={json.dumps(daily_feedback, sort_keys=True)}")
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
    skip_free_headcount=None,
    skip_web_discovery=None,
    skip_llm=None,
    llm_extractor=None,
    llm_max_calls=50,
    only_missing_headcount=False,
    only_missing_contacts=False,
    dry_run=True,
    csv_out="",
    job_csv_out="",
    email_csv_out="",
    priority_csv_out="",
    priority_gaps_csv_out="",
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

    offline_default = bool(skip_site_crawl and skip_wikidata)
    return _run_enrichment_core(
        filtered_jobs,
        raw_descs,
        existing,
        refresh_days=refresh_days,
        limit=limit,
        dry_run=dry_run,
        skip_site_crawl=skip_site_crawl,
        skip_wikidata=skip_wikidata,
        skip_free_headcount=offline_default if skip_free_headcount is None else skip_free_headcount,
        skip_web_discovery=offline_default if skip_web_discovery is None else skip_web_discovery,
        skip_llm=(offline_default and llm_extractor is None) if skip_llm is None else skip_llm,
        llm_extractor=llm_extractor,
        llm_max_calls=llm_max_calls,
        only_missing_headcount=only_missing_headcount,
        only_missing_contacts=only_missing_contacts,
        csv_out=csv_out,
        job_csv_out=job_csv_out,
        email_csv_out=email_csv_out,
        priority_csv_out=priority_csv_out,
        priority_gaps_csv_out=priority_gaps_csv_out,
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
            db.table("v_job_outreach_contacts").select("contact_index,mapped_department,headcount_source,employee_min,employee_max").range(0, 0).execute()
            db.rpc("save_job_contacts", {"p_rows": []}).execute()
        except Exception:
            raise RuntimeError(
                "Outreach database preflight failed. Verify service-role access and sql/contact_enrichment.sql."
            ) from None

    if sum(bool(getattr(args, flag, False)) for flag in ("getprospect_backfill", "rediscover", "llm_only")) > 1:
        raise ValueError("Choose one of backfill, rediscovery or LLM-only")
    usage = None if args.dry_run else Usage(db)
    getprospect = None
    if getattr(args, "getprospect_backfill", False):
        if args.dry_run or args.skip_paid or args.days or args.limit or args.only_missing_contacts or args.only_missing_headcount:
            raise ValueError("GetProspect requires --use-paid and an unfiltered live run")
        key = os.getenv("GETPROSPECT_API_KEY", "").strip()
        if not key:
            raise ValueError("GetProspect backfill requires GETPROSPECT_API_KEY")
        getprospect = GetProspect(key, usage=usage, env=os.environ)
        getprospect.limit_to_available()

    now = datetime.now(timezone.utc)
    jobs = load_live_jobs(db, days=args.days, today=now.date())
    existing = load_existing_company_contacts(db)
    if getprospect:
        eligible_jobs = [
            j for j in jobs
            if (dom := company_domain(j.get("company_website")))
            and (comp := existing.get(dom))
            and not comp.get("manual_override")
            and comp.get("headcount_source") != "conflict"
            and company_size(comp)[1] != "unknown"
        ]
        raw_descs = load_raw_descriptions(db, eligible_jobs)
    else:
        raw_descs = load_raw_descriptions(db, jobs)

    tracker = apollo = hunter = snov = None
    if not getprospect and not getattr(args, "llm_only", False) and not args.dry_run and getattr(args, "skip_paid", True) is False:
        tracker = CreditTracker(db=db, dry_run=False)
        tracker.load()
        apollo = ApolloProvider(
            os.getenv("APOLLO_API_KEY"), tracker,
            max_org_enrich=getattr(args, "apollo_max_org_enrich", None),
            max_credits_per_run=getattr(args, "apollo_max_credits_per_run", None),
        )
        hunter = HunterProvider(os.getenv("HUNTER_API_KEY"), tracker)
        if not hunter.disabled:
            hunter.sync_account()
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
        skip_free_headcount=getattr(args, "skip_free_headcount", False),
        skip_web_discovery=getattr(args, "skip_web_discovery", False),
        skip_llm=getattr(args, "skip_llm", False),
        llm_max_calls=getattr(args, "llm_max_calls", 50),
        only_missing_headcount=getattr(args, "only_missing_headcount", False),
        only_missing_contacts=getattr(args, "only_missing_contacts", False),
        csv_out=args.csv_out,
        job_csv_out=args.job_csv_out,
        email_csv_out=args.email_csv_out,
        priority_csv_out=getattr(args, "priority_csv_out", ""),
        priority_gaps_csv_out=getattr(args, "priority_gaps_csv_out", ""),
        summary_out=getattr(args, "summary_out", ""),
        max_workers=getattr(args, "max_workers", DEFAULT_MAX_WORKERS),
        getprospect=getprospect,
        usage=usage,
        rediscover=getattr(args, "rediscover", False),
        llm_only=getattr(args, "llm_only", False),
        runtime_budget_sec=(22 if getprospect else 30) * 60,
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
    p.add_argument("--llm-only", action="store_true", help="Resume grounded JD extraction from the live cache")
    p.add_argument("--rediscover", action="store_true", help="Refresh uncovered openings and domains without a primary provider")
    p.add_argument("--getprospect-backfill", action="store_true", help="Use GetProspect on the full live backlog")
    p.add_argument("--max-workers", type=int, default=DEFAULT_MAX_WORKERS, help="Parallel free-check workers (1-12)")
    p.add_argument("--dry-run", action="store_true", help="Do not write anything to Supabase")
    p.add_argument("--skip-site-crawl", action="store_true", help="Skip crawling company websites")
    p.add_argument("--skip-wikidata", action="store_true", help="Skip free Wikidata company enrichment")
    p.add_argument("--skip-free-headcount", action="store_true", help="Skip free public headcount lookups")
    p.add_argument("--skip-web-discovery", action="store_true", help="Skip free GitHub/public-web contact discovery")
    p.add_argument("--skip-llm", action="store_true", help="Skip optional grounded Groq extraction fallback")
    p.add_argument("--llm-max-calls", type=int, default=50, help="Per-run cap for optional Groq fallback calls")
    p.add_argument(
        "--apollo-max-org-enrich", type=int, default=None,
        help="Per-run cap for Apollo organizations/enrich calls (env APOLLO_MAX_ORG_ENRICH, default 10)",
    )
    p.add_argument(
        "--apollo-max-credits-per-run", type=int, default=None,
        help="Per-run cap for total Apollo credits (env APOLLO_MAX_CREDITS_PER_RUN, default 15)",
    )
    paid = p.add_mutually_exclusive_group()
    paid.add_argument("--skip-paid", action="store_true", default=True, help="Free signals only (default)")
    paid.add_argument("--use-paid", dest="skip_paid", action="store_false", help="Enable capped provider calls")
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
    p.add_argument("--priority-csv-out", default="", help="Local-only deduplicated priority outreach CSV")
    p.add_argument("--priority-gaps-csv-out", default="", help="Local-only uncontacted company/department gaps CSV")
    p.add_argument("--summary-out", default="", help="Write JSON run summary to path")
    p.add_argument("--smoke-test", action="store_true", help="Validate configured API keys without spending credits")
    return p.parse_args(argv)


if __name__ == "__main__":
    if run_pipeline(parse_args()).get("upsert_errors"):
        sys.exit(1)
