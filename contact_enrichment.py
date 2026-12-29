"""Enrich live jobs in Supabase with founder (<30) or recruiter-first (>=30) contacts."""

import argparse
import concurrent.futures
import csv
import ipaddress
import json
import os
import re
import socket
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.parse import unquote, urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from publishing import company_domain

USER_AGENT = "GFIContactEnrichment/1.0 (+https://growthforimpact.co)"
DEFAULT_REFRESH_DAYS = 90
DEFAULT_MAX_WORKERS = 6
DEFAULT_CRAWL_DEADLINE_SEC = 60.0
WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"
FUZZY_MIN_EMPLOYEES = 20
FUZZY_MAX_EMPLOYEES = 45
MAX_PAGE_BYTES = 512 * 1024
MAX_ROBOTS_BYTES = 128 * 1024
MAX_PAGES_PER_DOMAIN = 8
MAX_REDIRECTS = 4
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 8
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}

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
_SECOND_LEVEL_TLDS = {"co", "org", "net", "gov", "ac", "edu", "com"}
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

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}\b")
_OBFUSCATED_AT_BRACKET = r"[\[\(\{<]\s*(?:at|ät|@)\s*[\]\)\}>]"
_OBFUSCATED_DOT_BRACKET = r"[\[\(\{<]\s*(?:dot|punkt|\.)\s*[\]\)\}>]"
_OBFUSCATED_EMAIL_RE = re.compile(
    rf"\b([A-Za-z0-9][A-Za-z0-9._%+\-]{{0,63}})"
    rf"(?:\s*{_OBFUSCATED_AT_BRACKET}\s*|\s+(?:AT|ät)\s+|@)"
    rf"([A-Za-z0-9\-]+(?:\s*(?:{_OBFUSCATED_DOT_BRACKET}|\s+(?:DOT|punkt)\s+|\.)\s*[A-Za-z0-9\-]+)*"
    rf"(?:\s*{_OBFUSCATED_DOT_BRACKET}\s*|\s+(?:DOT|punkt)\s+|\.)[A-Za-z]{{2,12}})\b"
)
_OBFUSCATED_PLAIN_WORD_RE = re.compile(
    r"\b([A-Za-z0-9][A-Za-z0-9._%+\-]{0,63})\s+at\s+"
    r"([A-Za-z0-9\-]+(?:\s+dot\s+[A-Za-z0-9\-]+)*\s+dot\s+[A-Za-z]{2,10})\b",
    re.I,
)
_LINKEDIN_IN_RE = re.compile(
    r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9\-_%]+/?", re.I
)
_LINKEDIN_COMPANY_RE = re.compile(
    r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/company/[A-Za-z0-9\-_%]+/?", re.I
)
_HIRING_CLUE_RE = re.compile(
    r"\b(?:report(?:s|ing)?\s+to|hiring\s+manager|talent\s+acquisition|recruiter|"
    r"reach\s+out\s+to|send\s+your\s+(?:cv|resume)|apply\s+directly)\b",
    re.I,
)
_BOILERPLATE_LINE_RE = re.compile(
    r"\b(?:accommodation|accommodations|accomodation|accessibility|accessiblity|"
    r"reasonable\s+adjustment|disabilit(?:y|ies)|privacy(?:\s+policy)?|"
    r"data\s+protection|gdpr|dsgvo|dpo|datenschutz(?:erkl[aä]rung|beauftragte[rn]?)?|"
    r"barrierefrei(?:heit)?|schwerbehind(?:ert(?:e|en|er|envertretung)?|erung)|behinderung|"
    r"gleichstellung(?:sbeauftragte)?|gleichbehandlung|chancengleichheit|"
    r"betriebsrat|personalrat|vertrauensperson|hinweisgeber(?:schutz)?|"
    r"equal[\s\-]+opportunit|affirmative\s+action|protected\s+veteran|e[\s\-]?verify|"
    r"unsubscribe|abmelden|phishing|scam|fraud(?:ulent)?|impersonat|missbrauch|betrug|"
    r"whistleblow|ethics\s+hotline|speak\s+up)\b",
    re.I,
)
_NAME_BEFORE_EMAIL_RE = re.compile(
    r"(?:contact|reach\s+out\s+to|email|send\s+(?:it|your\s+(?:cv|resume))\s+to|attn[:\s]+)\s+"
    r"([A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20}){1,2})\b"
)
_INLINE_ROLE_NAME_RE = re.compile(
    r"\b(?:managing\s+director|gesch[aä]ftsf[uü]hrer(?:in)?|chief\s+executive(?:\s+officer)?|"
    r"co[\s\-]?founder(?:\s*&\s*ceo)?|founder(?:\s*&\s*ceo)?|head\s+of\s+talent|"
    r"talent\s+acquisition(?:\s+manager|\s+lead)?|recruiter|hr\s+manager|head\s+of\s+hr|"
    r"head\s+of\s+people)\s*[:\-–—]\s*([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'\-]+"
    r"(?:\s+(?:[A-Z]\.|van|de|von|da|di|der|bin|al|[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'\-]+)){1,3})\b",
    re.I,
)
_PERSON_TOKEN_RE = re.compile(r"^[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'\-]{1,24}$")
_MIDDLE_PARTICLES = {"van", "de", "von", "da", "di", "der", "den", "bin", "al", "la"}
_NON_NAME_WORDS = {
    "our", "the", "and", "for", "with", "about", "team", "meet", "read", "more",
    "view", "learn", "bio", "profile", "contact", "email", "click", "join", "careers",
    "jobs", "head", "chief", "director", "manager", "founder", "co-founder", "ceo",
    "cto", "coo", "cfo", "vp", "lead", "senior", "junior", "talent", "people",
    "human", "resources", "recruiter", "recruiting", "recruitment", "hiring",
    "company", "privacy", "policy", "terms", "cookie", "cookies", "home", "page",
    "blog", "news", "press", "india", "delhi", "mumbai", "bangalore", "bengaluru",
    "global", "climate", "energy", "solar", "green", "impact", "sustainability",
    "sustainable", "carbon", "water", "power", "grid", "ventures", "capital", "labs",
    "tech", "technologies", "solutions", "services", "partners", "group", "inc",
    "ltd", "llc", "pvt", "gmbh", "follow", "linkedin", "twitter", "get", "touch",
    "reach", "send", "apply", "open", "roles", "positions", "all", "rights",
    "reserved", "copyright", "board", "advisor", "advisors", "investor", "investors",
    "engineering", "operations", "marketing", "sales", "finance", "legal", "product",
    "design", "growth", "strategy", "data", "science", "office", "hq", "berlin",
    "london", "munich", "hamburg", "zurich", "europe", "asia", "america", "world",
    "we", "you", "your", "us", "hello", "welcome", "why", "how", "what", "who",
    "work", "life", "culture", "mission", "vision", "values", "awards", "story",
    "faq", "support", "help", "impressum", "datenschutz", "karriere", "kontakt",
    "early", "career", "process", "sensible", "federal", "corporate", "development",
    "united", "states", "middle", "osaka", "gas", "recruitment", "electric", "electro",
    "automotive", "mobility", "robotics", "foundation", "initiative", "institute",
    "academy", "program", "programme", "department", "division", "sector", "region",
    "apac", "emea", "amea", "latam", "usa", "uk", "eu", "finland", "sweden", "germany",
    "france", "vietnam", "japan", "china", "australia", "canada", "ireland", "africa",
    "pacific", "atlantic", "international", "national", "center", "centre", "council",
    "alliance", "network", "nexus", "forum", "summit", "leadership", "awards", "trust",
    "society", "zero", "waste", "clean", "smart", "digital", "cyber", "cloud", "quantum",
    "enterprise", "commercial", "industrial", "consumer", "retail", "products", "systems",
    "platform", "analytics", "research", "insights", "stories", "events", "projects",
    "reports", "resources", "opportunities", "overview", "summary", "environment",
    "battery", "storage", "hydrogen", "nuclear", "thermal", "biomass", "recycling",
    "circular", "rewards", "total", "compensation", "benefits",
}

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
    r"goal\s+of|plan(?:ning)?\s+to|since|founded\s+in|established\s+in|in|for)\s*$|"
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

_INVALID_EMAIL_TLDS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".woff", ".woff2",
)
_PLACEHOLDER_DOMAINS = {
    "example.com", "example.org", "example.net", "sentry.io", "wixpress.com",
    "email.com", "domain.com", "test.com", "company.com", "yourcompany.com",
    "mailinator.com", "localhost",
}
_FREEMAIL_DOMAINS = {
    "gmail.com", "yahoo.com", "yahoo.co.in", "hotmail.com", "outlook.com",
    "live.com", "icloud.com", "proton.me", "protonmail.com", "rediffmail.com",
}
_BOILERPLATE_LOCALS = {
    "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "bounce",
    "bounces", "privacy", "privacy-policy", "candidateprivacy", "recruitingprivacy",
    "careers-privacy", "talentprivacy", "hrprivacy", "dpo", "gdpr", "dsgvo",
    "dataprotection", "datenschutz", "datenschutzbeauftragter", "datenschutzbeauftragte",
    "legal", "legalnotice", "recht", "rechtsabteilung", "compliance", "impressum",
    "accessibility", "accessiblity", "accommodations", "accommodation", "accomodation",
    "accomodations", "barrierefreiheit", "disability", "schwerbehindert",
    "schwerbehinderung", "schwerbehindertenvertretung", "sbv", "gleichstellung",
    "gleichstellungsbeauftragte", "diversity", "diversityandinclusion", "dei", "inklusion",
    "inclusion", "eeo", "eeoc", "eoe", "support", "customersupport", "help",
    "helpdesk", "hilfe", "kundenservice", "billing", "accounts", "invoice",
    "invoices", "buchhaltung", "rechnung", "rechnungen", "finance", "treasury",
    "abuse", "security", "webmaster", "postmaster", "unsubscribe", "press", "pr",
    "presse", "media", "marketing", "sales", "vertrieb", "partnerships", "partners",
    "investors", "investor", "investorrelations", "ir", "kommunikation", "feedback",
    "complaints", "beschwerde", "beschwerden", "ethics", "whistleblower",
    "hinweisgeber", "vertrauensperson", "betriebsrat", "personalrat", "newsletter",
    "alerts", "notifications", "spam", "phishing", "fraud", "scam", "scams",
    "grievance", "grievances", "complaint", "posh", "icc", "vigilance", "nodal",
    "secretarial", "cosec", "cs", "procurement", "purchasing", "vendor", "vendors",
    "supplier", "suppliers", "tender", "tenders", "rfp", "cr", "csr", "esg",
    "sustainability", "ombudsman", "ombudsperson", "tax", "audit", "payroll",
}
_BOILERPLATE_KEYWORDS = {
    "noreply", "donotreply", "privacy", "gdpr", "dsgvo", "dataprotection",
    "datenschutz", "datenschutzbeauftragter", "datenschutzbeauftragte",
    "accessibility", "accessiblity", "accommodation", "accommodations",
    "accomodation", "accomodations", "barrierefreiheit", "disability",
    "disabilities", "schwerbehindert", "schwerbehinderung",
    "schwerbehindertenvertretung", "gleichstellung", "gleichstellungsbeauftragte", "inklusion",
    "betriebsrat", "personalrat", "hinweisgeber", "vertrauensperson",
    "whistleblower", "ethics", "compliance", "legal", "security", "abuse",
    "phishing", "scam", "fraud", "unsubscribe", "billing", "invoice", "invoices",
    "newsletter", "notifications", "alerts", "postmaster", "webmaster", "eeoc",
    "grievance", "grievances", "complaint", "complaints", "posh", "vigilance",
    "nodal", "secretarial", "cosec", "procurement", "purchasing", "vendor", "vendors",
    "supplier", "suppliers", "tender", "tenders", "rfp", "ombudsman", "ombudsperson",
    "payroll", "investor", "investors", "stockholder", "shareholder",
}
_BOILERPLATE_SUBSTRINGS = (
    "investorrelations", "mediarelations", "pressroom", "donotreply", "noreply",
    "grievance", "whistleblow", "datenschutz", "barrierefreiheit", "schwerbehind",
    "stockholder", "shareholder",
)
_GENERIC_LOCALS = {
    "hr", "careers", "career", "jobs", "job", "talent", "people", "hiring",
    "recruitment", "recruiting", "hello", "contact", "info", "team", "founders",
    "founder", "admin", "office", "enquiry", "inquiry", "enquiries", "inquiries",
    "connect", "mail", "hi", "general", "work", "join", "joinus", "apply",
    "kontakt", "karriere", "bewerbung", "bewerbungen", "personal",
    "business", "biz", "bizdev", "bd", "bdindia", "research", "rd", "namaste",
    "sales", "marketing", "partnerships", "partner", "corp", "corporate",
    "communications", "comms", "media", "press", "hey", "hola", "bonjour",
    "hallo", "ciao", "desk", "reception", "frontdesk", "administration", "ops",
    "operations", "service", "services", "care", "customercare", "clientcare",
    "queries", "query", "help", "support", "email", "studio", "labs", "india",
    "global", "hq", "mumbai", "delhi", "bangalore", "bengaluru", "investor",
    "investors", "esg", "csr", "sustainability", "impact", "events", "event",
    "training", "academy", "alumni", "education", "community", "outreach",
    "program", "programs", "programme", "ssg", "grow", "growth", "product",
    "tech", "it", "engineering", "design", "content", "editorial", "social",
    "digital", "brand", "pr", "ir", "finance", "accounts", "procurement",
    "reachus", "contactus", "writeus", "sayhello", "getintouch", "hellothere",
    "talktous", "askus", "hellochina", "helloindia",
    "indonesia", "philippines", "vietnam", "thailand", "malaysia", "singapore",
    "china", "japan", "australia", "europe", "africa", "americas", "apac",
    "emea", "latam", "usa", "uk", "germany", "france", "brazil", "mexico",
}
_GENERIC_COMPOUND_MODIFIERS = {"us", "uk", "eu", "apac", "emea", "team", "desk", "info", "dev"}
_RECRUITING_GENERIC_LOCALS = {
    "hr", "careers", "career", "jobs", "job", "talent", "people", "hiring",
    "recruitment", "recruiting", "join", "joinus", "apply", "founders", "founder",
    "karriere", "bewerbung", "bewerbungen", "personal",
}
_CONTACT_POINT_SKIP_TYPES = (
    "privacy", "legal", "security", "accessibility", "billing", "support",
    "sales", "press", "investor", "abuse", "compliance",
)

_FOUNDER_RE = re.compile(
    r"\b(?:co[\s\-]?founder|founder|founding\s+partner|managing\s+partner|"
    r"mitgr[uü]nder(?:in)?|gr[uü]nder(?:in)?)\b",
    re.I,
)
_EXEC_RE = re.compile(
    r"\b(?:chief\s+executive|ceo|managing\s+director|president|"
    r"gesch[aä]ftsf[uü]hrer(?:in)?|vorstand)\b",
    re.I,
)
_RECRUITER_RE = re.compile(
    r"\b(?:talent\s+acquisition|recruiter|recruiting|recruitment|head\s+of\s+talent|"
    r"talent\s+lead|sourcer|staffing|talent\s+partner|personalreferent(?:in)?)\b",
    re.I,
)
_HR_RE = re.compile(
    r"\b(?:hr\s+manager|head\s+of\s+hr|head\s+of\s+people|people\s+(?:ops|operations|and\s+culture|"
    r"partner|lead)|human\s+resources|hrbp|chief\s+people\s+officer|hr\s+lead|"
    r"hr\s+executive|hr\s+generalist|hr\s+director|hr\s+business\s+partner|"
    r"personalleiter(?:in)?)\b",
    re.I,
)
_DEPT_HEAD_RE = re.compile(
    r"\b(?:head\s+of|vice\s+president|\bvp\b|director\s+of|engineering\s+manager|\bcto\b|\bcoo\b)\b",
    re.I,
)
_EXCLUDED_ROLE_RE = re.compile(
    r"\b(?:former|ex[\-\s]|retired|late|investor|advisor|advisory|board\s+observer|"
    r"mentor|testimonial|customer|client|venture\s+capitalist|vc|invests?\s+in|"
    r"portfolio\s+founder|speaker|panelist|keynote|author\s+of|featured\s+in|"
    r"recruitment\s+process)\b",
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

_NORM_BOILERPLATE_LOCALS = {re.sub(r"[._+\-]", "", x) for x in _BOILERPLATE_LOCALS}

CSV_FIELDS = [
    "domain", "company_name", "company_website", "jobs_30d", "employee_count",
    "headcount_source", "size_bucket", "target_role", "primary_name", "primary_title",
    "primary_email", "primary_email_type", "primary_email_verified",
    "primary_linkedin_url", "company_linkedin_url", "mx_valid",
    "source_provider", "confidence", "alt_contacts_count", "alt_contacts_json",
    "notes", "last_error",
]

FOUNDER_TITLES = [
    "Founder", "Co-Founder", "Chief Executive Officer", "CEO", "Managing Director",
]
RECRUITER_FIRST_TITLES = [
    "Talent Acquisition Manager", "Talent Acquisition", "Technical Recruiter",
    "Recruiter", "Head of Talent", "HR Manager", "Head of People", "Human Resources",
]


def _host_without_www(host):
    return (host or "").strip().lower().rstrip(".").removeprefix("www.")


def _brand_label(host):
    h = _host_without_www(host)
    if not h:
        return ""
    parts = h.split(".")
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL_TLDS and len(parts[-1]) == 2:
        return parts[-3]
    if len(parts) >= 2:
        return parts[-2]
    return parts[0]


def _parent_domain(domain):
    parts = _host_without_www(domain).split(".")
    if len(parts) < 3:
        return None
    if len(parts) == 3 and parts[-2] in _SECOND_LEVEL_TLDS and len(parts[-1]) == 2:
        return None
    return ".".join(parts[1:])


def _company_brand_tokens(company_name="", domain=""):
    tokens = set()
    bl = re.sub(r"[^a-z0-9]", "", _brand_label(domain).lower())
    if len(bl) >= 3:
        tokens.add(bl)
    for w in re.split(r"[^a-z0-9]+", f"{company_name or ''} {_brand_label(domain)}".lower()):
        if len(w) >= 3 and w not in _OWN_TOKEN_STOPWORDS:
            tokens.add(w)
    return tokens


def _matches_company_email_domain(email_domain, comp_domain):
    if not comp_domain:
        return True
    if _is_same_or_subdomain(email_domain, comp_domain):
        return True
    eb = _brand_label(email_domain)
    cb = _brand_label(comp_domain)
    return bool(eb and cb and len(cb) >= 4 and eb == cb)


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


def _is_same_or_subdomain(host, domain):
    h = _host_without_www(host)
    d = _host_without_www(domain)
    return bool(h and d and (h == d or h.endswith("." + d)))


def _is_public_ip(ip_obj):
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        ip_obj = mapped
    return ip_obj.is_global


def is_safe_public_url(url, resolve_dns=True, cache=None):
    """Reject non-http(s) schemes, credentials, local hostnames, and non-global IPs."""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if parsed.username or parsed.password:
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
    robot_parser=None,
    robot_origin=None,
    robot_cache=None,
):
    """GET a public http(s) URL with SSRF checks on every redirect hop and bounded byte reads."""
    current = url
    for hop in range(max_redirects + 1):
        if not is_safe_public_url(current, resolve_dns=True, cache=safe_hosts):
            return None, None
        parsed = urlparse(current)
        origin = f"{parsed.scheme}://{parsed.netloc}".lower()
        if robot_cache is not None:
            rp = robot_cache.get(origin)
            if rp is None:
                rp = _load_robots(origin, session, safe_hosts=safe_hosts)
                robot_cache[origin] = rp
            if not rp.can_fetch(USER_AGENT, current):
                return None, None
        elif robot_parser is not None and robot_origin == origin:
            if not robot_parser.can_fetch(USER_AGENT, current):
                return None, None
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


def _clean_email(raw):
    email = unquote(str(raw or "")).strip().strip(".,;:()[]<>\"'").lower()
    if email.startswith("mailto:"):
        email = email[7:].split("?", 1)[0].strip()
    if "@" not in email or email.count("@") != 1:
        return ""
    local, dom = email.split("@", 1)
    if not local or not dom or "." not in dom:
        return ""
    if any(ch.isspace() for ch in email):
        return ""
    if any(dom.endswith(ext) for ext in _INVALID_EMAIL_TLDS):
        return ""
    if dom in _PLACEHOLDER_DOMAINS or dom.endswith(".example.com"):
        return ""
    if re.match(r"^(?:no[\-_]?reply|do[\-_]?not[\-_]?reply)", local):
        return ""
    return email


def _deobfuscate_line(text):
    """Replace obfuscated email tokens like 'name [at] domain [dot] com' inline."""
    if not text:
        return ""

    def _rebuild(match):
        local = match.group(1).strip(" .")
        dom_raw = match.group(2)
        dom = re.sub(rf"\s*{_OBFUSCATED_DOT_BRACKET}\s*", ".", dom_raw)
        dom = re.sub(r"\s+(?:dot|punkt)\s+", ".", dom, flags=re.I)
        dom = re.sub(r"\s*\.\s*", ".", dom).strip(" .")
        candidate = f"{local}@{dom}"
        return candidate if _clean_email(candidate) else match.group(0)

    out = _OBFUSCATED_EMAIL_RE.sub(_rebuild, text)
    out = _OBFUSCATED_PLAIN_WORD_RE.sub(_rebuild, out)
    return out


def is_boilerplate_email(email):
    cleaned = _clean_email(email)
    if not cleaned:
        return True
    local = cleaned.split("@", 1)[0]
    norm = re.sub(r"[._+\-]", "", local)
    if local in _BOILERPLATE_LOCALS or norm in _NORM_BOILERPLATE_LOCALS:
        return True
    if any(sub in norm for sub in _BOILERPLATE_SUBSTRINGS):
        return True
    tokens = [p for p in re.split(r"[._+\-]", local) if p]
    return any(tok in _BOILERPLATE_KEYWORDS for tok in tokens)


def is_generic_email(email):
    cleaned = _clean_email(email)
    if not cleaned:
        return True
    local = cleaned.split("@", 1)[0]
    parts = [p for p in re.split(r"[._+\-]", local) if p]
    if local in _GENERIC_LOCALS or (len(parts) == 1 and parts[0] in _GENERIC_LOCALS):
        return True
    if parts and all(p in _GENERIC_LOCALS or p in _GENERIC_COMPOUND_MODIFIERS for p in parts):
        return True
    return False


def _clean_linkedin(url):
    u = (url or "").strip().rstrip(").,;:\"'")
    if not u.startswith(("http://", "https://")):
        return ""
    parsed = urlparse(u)
    host = (parsed.hostname or "").lower()
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return ""
    path = parsed.path.rstrip("/")
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2 or parts[0] not in {"in", "company"}:
        return ""
    slug = parts[1]
    if slug.lower() in {"example", "linkedin", "your-profile", "company"}:
        return ""
    return f"https://www.linkedin.com/{parts[0]}/{slug}"


def _looks_like_person_name(raw_name, brand_tokens=()):
    name = re.sub(r"\s+", " ", str(raw_name or "")).strip(" .,;:|—–-")
    if not (5 <= len(name) <= 50):
        return False
    tokens = name.split(" ")
    if not (2 <= len(tokens) <= 4):
        return False
    if role_category(name) != "other":
        return False
    brand_set = {b.lower() for b in brand_tokens if len(b) >= 4}
    for idx, tok in enumerate(tokens):
        low = tok.lower().rstrip(".")
        if low in _NON_NAME_WORDS:
            return False
        if brand_set and low in brand_set:
            return False
        if idx > 0 and idx < len(tokens) - 1 and (low in _MIDDLE_PARTICLES or re.fullmatch(r"[A-Z]\.", tok)):
            continue
        if not _PERSON_TOKEN_RE.match(tok):
            return False
    return True


def _html_to_text_and_links(raw):
    if not raw:
        return "", [], []
    if "<" in raw and ">" in raw:
        soup = BeautifulSoup(raw, "html.parser")
        mailtos = []
        linkedins = []
        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            if href.lower().startswith("mailto:"):
                addr = href[7:].split("?", 1)[0]
                mailtos.append(addr)
            elif "linkedin.com/" in href.lower():
                linkedins.append(href)
        for tag in soup(["script", "style", "noscript", "template"]):
            tag.decompose()
        return soup.get_text("\n", strip=True), mailtos, linkedins
    return str(raw), [], []


def extract_jd_contacts(raw_description, comp_domain=""):
    """Extract non-boilerplate plain/obfuscated emails, LinkedIn URLs, and hiring clues."""
    text, mailtos, href_linkedins = _html_to_text_and_links(raw_description)
    if not text and not mailtos and not href_linkedins:
        return None

    clean_lines = [_deobfuscate_line(ln.strip()) for ln in text.splitlines() if ln.strip()]
    safe_emails = []
    seen_safe = set()
    boilerplate_only = set()

    for ln in clean_lines:
        segments = re.split(r"(?<=[.!?])\s+", ln) if len(ln) > 240 else [ln]
        for seg in segments:
            is_boiler = bool(_BOILERPLATE_LINE_RE.search(seg))
            for raw in _EMAIL_RE.findall(seg):
                em = _clean_email(raw)
                if not em or is_boilerplate_email(em):
                    continue
                if is_boiler:
                    boilerplate_only.add(em)
                elif em not in seen_safe:
                    seen_safe.add(em)
                    safe_emails.append(em)

    for raw in mailtos:
        em = _clean_email(raw)
        if not em or is_boilerplate_email(em) or em in seen_safe:
            continue
        if em not in boilerplate_only:
            seen_safe.add(em)
            safe_emails.append(em)

    linkedin_in = []
    seen_li = set()
    for candidate in href_linkedins + _LINKEDIN_IN_RE.findall(text):
        li = _clean_linkedin(candidate)
        if li and "/in/" in li and li not in seen_li:
            seen_li.add(li)
            linkedin_in.append(li)

    hiring_clue = None
    for ln in clean_lines:
        if _HIRING_CLUE_RE.search(ln) and not _BOILERPLATE_LINE_RE.search(ln):
            hiring_clue = ln[:240]
            break

    def _email_rank(em):
        dom = em.split("@", 1)[1]
        matches_company = bool(comp_domain and _is_same_or_subdomain(dom, comp_domain))
        personal = not is_generic_email(em)
        recruiting_generic = em.split("@", 1)[0] in _RECRUITING_GENERIC_LOCALS
        not_freemail = dom not in _FREEMAIL_DOMAINS
        return (personal, matches_company, recruiting_generic, not_freemail)

    best_email = max(safe_emails, key=_email_rank) if safe_emails else None
    contact_name = None
    if best_email:
        for ln in clean_lines:
            if best_email in ln.lower():
                m = _NAME_BEFORE_EMAIL_RE.search(ln)
                if m and _looks_like_person_name(m.group(1)):
                    contact_name = m.group(1).strip()
                break

    best_li = linkedin_in[0] if linkedin_in else None
    if not best_email and not best_li and not hiring_clue:
        return None
    return {
        "contact_name": contact_name,
        "contact_email": best_email,
        "contact_linkedin_url": best_li,
        "hiring_clue": hiring_clue,
        "emails": safe_emails[:10],
        "linkedin_urls": linkedin_in[:10],
    }


def _parse_int_count(raw):
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        n = int(round(raw))
        return n if 1 <= n <= 5_000_000 else None
    text = str(raw).replace(",", "").strip()
    m_range = re.search(r"(\d{1,6})\s*[-–]\s*(\d{1,6})", text)
    if m_range:
        lo, hi = int(m_range.group(1)), int(m_range.group(2))
        if 1 <= lo < hi <= max(lo * 4, lo + 100):
            return int(round((lo + hi) / 2))
        return None
    m = re.search(r"\d{1,6}", text)
    if not m:
        return None
    n = int(m.group(0))
    return n if 1 <= n <= 5_000_000 else None


def extract_headcount_from_text(text):
    """Extract high-precision explicit company headcount from visible text or meta descriptions."""
    if not text:
        return None
    norm = text.replace("\u00a0", " ")
    for pat in _HEADCOUNT_PATTERNS:
        for m in pat.finditer(norm):
            prev_ctx = norm[max(0, m.start() - 45) : m.start()]
            if _HEADCOUNT_PREV_REJECT_RE.search(prev_ctx):
                continue
            next_ctx = norm[m.end() : m.end() + 35]
            if _HEADCOUNT_NEXT_REJECT_RE.search(next_ctx):
                continue
            raw_lo = int(m.group(1).replace(",", ""))
            if m.lastindex and m.lastindex >= 2 and m.group(2):
                raw_hi = int(m.group(2).replace(",", ""))
                if not (2 <= raw_lo < raw_hi <= max(raw_lo * 4, raw_lo + 100)):
                    continue
                val = int(round((raw_lo + raw_hi) / 2))
            else:
                val = raw_lo
            if 2 <= val <= 500_000:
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
    name = (item.get("name") or "").strip()
    if not _looks_like_person_name(name, brand_tokens=brand_tokens):
        return None
    raw_title = item.get("jobTitle") or default_title or ""
    if isinstance(raw_title, list):
        raw_title = str(raw_title[0]) if raw_title else ""
    title = _clean_title(raw_title)
    if not title or _is_foreign_company_title(title, company_name=company_name, domain=domain):
        return None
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

    def _walk(node, depth=0, is_sub_org=False):
        if depth > 5:
            return
        if isinstance(node, list):
            for el in node:
                _walk(el, depth + 1, is_sub_org=is_sub_org)
            return
        if not isinstance(node, dict):
            return
        if "@graph" in node:
            _walk(node["@graph"], depth + 1, is_sub_org=is_sub_org)

        raw_type = node.get("@type")
        if _is_org_type(raw_type):
            if out["employee_count"] is None and not is_sub_org and "numberOfEmployees" in node:
                ne = node["numberOfEmployees"]
                if isinstance(ne, dict):
                    if ne.get("value") is not None:
                        out["employee_count"] = _parse_int_count(ne.get("value"))
                    elif ne.get("minValue") is not None and ne.get("maxValue") is not None:
                        lo = _parse_int_count(ne.get("minValue"))
                        hi = _parse_int_count(ne.get("maxValue"))
                        if lo and hi and lo <= hi <= max(lo * 4, lo + 100):
                            out["employee_count"] = int(round((lo + hi) / 2))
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

            for sub_key in ("subOrganization", "department"):
                if node.get(sub_key):
                    _walk(node[sub_key], depth + 1, is_sub_org=True)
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


def extract_site_people(html, domain="", company_name=""):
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
            abs_url = urljoin(root_url, raw_href)
            p = urlparse(abs_url)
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


def classify_size(employee_count):
    """Return (size_bucket, target_role, is_fuzzy)."""
    if employee_count is None:
        return "unknown", "unknown", False
    try:
        n = int(employee_count)
    except (TypeError, ValueError):
        return "unknown", "unknown", False
    if n <= 0:
        return "unknown", "unknown", False
    is_fuzzy = FUZZY_MIN_EMPLOYEES <= n <= FUZZY_MAX_EMPLOYEES
    if n < 30:
        return "startup_lt30", "founder", is_fuzzy
    if n <= 300:
        return "mid_30_300", "hiring_manager_or_ta", is_fuzzy
    return "enterprise_gt300", "hiring_manager_or_ta", False


def role_category(title):
    t = title or ""
    if _FOUNDER_RE.search(t):
        return "founder"
    if _RECRUITER_RE.search(t):
        return "recruiter"
    if _HR_RE.search(t):
        return "hr"
    if _EXEC_RE.search(t):
        return "exec"
    if _DEPT_HEAD_RE.search(t):
        return "dept_head"
    return "other"


def _candidate_score(cand, target_role, departments=(), prefer_actionable=False):
    em = cand.get("email") or ""
    li = cand.get("linkedin_url") or ""
    title = cand.get("title") or ""
    if cand.get("is_generic_inbox") or (not cand.get("name") and em and is_generic_email(em)):
        local = em.split("@", 1)[0] if "@" in em else ""
        base = 24 if local in _RECRUITING_GENERIC_LOCALS else 16
        status = cand.get("email_status") or ""
        if status == "verified":
            return base + 10
        if status == "invalid":
            return base - 50
        return base + 5

    # Unnamed direct personal email discovered on company site (e.g., first.last@company.com).
    if not cand.get("name") and em and not is_generic_email(em) and cand.get("source_kind") != "jd":
        status = cand.get("email_status") or ""
        base = 62
        if status == "verified":
            return base + 25
        if status == "invalid":
            return base - 50
        return base + 15

    cat = role_category(title)
    if cand.get("source_kind") == "jd" and cat == "other":
        base = {"founder": 65, "hiring_manager_or_ta": 78}.get(target_role, 72)
    elif target_role == "founder":
        base_map = {"founder": 100, "exec": 85, "recruiter": 45, "hr": 40, "dept_head": 35, "other": 10}
        base = base_map[cat]
    elif target_role == "hiring_manager_or_ta":
        # Recruiter first per product rule, then HR, then department head.
        base_map = {"recruiter": 100, "hr": 82, "dept_head": 58, "exec": 30, "founder": 25, "other": 10}
        base = base_map[cat]
    else:
        base_map = {"founder": 85, "recruiter": 80, "hr": 72, "exec": 65, "dept_head": 50, "other": 10}
        base = base_map[cat]

    score = base
    title_low = title.lower()
    if cat == "dept_head" and departments:
        for dept in departments:
            words = [w for w in re.split(r"[^a-z0-9]+", (dept or "").lower()) if len(w) >= 4]
            if any(w in title_low for w in words):
                score += 15
                break
    if em:
        status = cand.get("email_status") or ""
        if status == "verified":
            score += 20
        elif status == "invalid":
            score -= 50
        else:
            score += 10
        if not is_generic_email(em):
            score += 5
    elif li:
        score += 8
    elif prefer_actionable:
        # Keep name-only (confidence=none) records ranked among themselves, below actionable leads.
        score = max(1, base // 10)
    if cand.get("jd_count", 0) > 1:
        score += min(cand["jd_count"], 5)
    return score


def normalize_email_status(raw_status, email, mx_valid):
    if not email:
        return "unknown"
    s = (raw_status or "").strip().lower()
    if s in {"verified", "valid"}:
        return "verified"
    if s in {"invalid", "bounced", "undeliverable"} or mx_valid is False:
        return "invalid"
    if mx_valid is True:
        return "mx_valid"
    return "unverified"


def _email_type(email, title, source_kind="provider", name=None):
    if not email:
        return "none"
    if is_generic_email(email) or (not name and (title or "") == "Company inbox"):
        return "general_inbox"
    if source_kind == "jd":
        return "hiring_manager_jd"
    cat = role_category(title)
    if cat in {"founder", "exec"}:
        return "founder_or_exec"
    if cat in {"recruiter", "hr"}:
        return "recruiting_hr"
    return "direct_named"


def _compute_confidence(email_type, verified_status, linkedin_url):
    if email_type in {"founder_or_exec", "recruiting_hr", "direct_named", "hiring_manager_jd"}:
        if verified_status == "verified":
            return "high"
        if verified_status == "mx_valid":
            return "medium"
        if verified_status == "unverified":
            return "low"
        return "none"
    if email_type == "general_inbox":
        return "low" if verified_status in {"verified", "mx_valid"} else "none"
    if linkedin_url:
        return "low"
    return "none"


def build_jd_consensus_candidates(jd_rows):
    """Aggregate extracted JD contacts per domain into jd_consensus candidate records."""
    by_dom_email = defaultdict(dict)
    by_dom_li = defaultdict(dict)

    for row in jd_rows:
        dom = (row.get("domain") or "").strip().lower()
        if not dom:
            continue
        clue = row.get("hiring_clue") or ""
        name = row.get("contact_name") if _looks_like_person_name(row.get("contact_name")) else None
        best_li = _clean_linkedin(row.get("contact_linkedin_url")) or None

        for em_raw in (row.get("emails") or ([row["contact_email"]] if row.get("contact_email") else [])):
            em = _clean_email(em_raw)
            if not em or is_boilerplate_email(em):
                continue
            entry = by_dom_email[dom].setdefault(
                em,
                {
                    "count": 0,
                    "name": None,
                    "linkedin_url": None,
                    "clue": "",
                    "matches_domain": _is_same_or_subdomain(em.split("@", 1)[1], dom),
                    "generic": is_generic_email(em),
                },
            )
            entry["count"] += 1
            if em == row.get("contact_email"):
                if name and not entry["name"]:
                    entry["name"] = name
                if best_li and not entry["linkedin_url"]:
                    entry["linkedin_url"] = best_li
            if clue and not entry["clue"]:
                entry["clue"] = clue

        for li_raw in (row.get("linkedin_urls") or ([best_li] if best_li else [])):
            li = _clean_linkedin(li_raw)
            if not li or "/in/" not in li:
                continue
            entry = by_dom_li[dom].setdefault(li, {"count": 0, "name": None, "clue": ""})
            entry["count"] += 1
            if li == best_li and name and not entry["name"]:
                entry["name"] = name
            if clue and not entry["clue"]:
                entry["clue"] = clue

    out = {}
    all_doms = set(by_dom_email) | set(by_dom_li)
    for dom in all_doms:
        cands = []
        used_lis = set()
        email_items = sorted(
            by_dom_email.get(dom, {}).items(),
            key=lambda kv: (
                not kv[1]["generic"],
                kv[1]["matches_domain"],
                kv[1]["count"],
                bool(kv[1]["name"]),
                bool(kv[1]["linkedin_url"]),
            ),
            reverse=True,
        )
        for em, meta in email_items[:5]:
            if meta["linkedin_url"]:
                used_lis.add(meta["linkedin_url"])
            if meta["generic"]:
                local = em.split("@", 1)[0]
                title = "Recruiting inbox" if local in _RECRUITING_GENERIC_LOCALS else "Company inbox"
            else:
                clue_low = meta["clue"].lower()
                if "talent acquisition" in clue_low or "recruiter" in clue_low:
                    title = "Recruiter (JD)"
                else:
                    title = "Hiring Contact (JD)"
            cands.append({
                "name": meta["name"],
                "title": title,
                "email": em,
                "email_status": "unverified",
                "linkedin_url": meta["linkedin_url"],
                "provider": "jd_consensus",
                "source_kind": "jd",
                "is_generic_inbox": meta["generic"] and not meta["name"],
                "jd_count": meta["count"],
            })

        li_items = sorted(
            by_dom_li.get(dom, {}).items(),
            key=lambda kv: (kv[1]["count"], bool(kv[1]["name"])),
            reverse=True,
        )
        for li, meta in li_items[:3]:
            if li in used_lis:
                continue
            cands.append({
                "name": meta["name"],
                "title": "Hiring Contact (JD)",
                "email": None,
                "email_status": "unknown",
                "linkedin_url": li,
                "provider": "jd_consensus",
                "source_kind": "jd",
                "jd_count": meta["count"],
            })
        if cands:
            out[dom] = cands
    return out


def select_company_contact(
    size_bucket,
    target_role,
    is_fuzzy,
    candidates,
    site_info=None,
    mx_valid=None,
    mail_provider=None,
):
    """Pick the best primary contact and keep runners-up / alternate bucket contacts."""
    usable = []
    for raw in candidates:
        c = dict(raw)
        em = _clean_email(c.get("email"))
        if em and is_boilerplate_email(em):
            em = ""
        status = normalize_email_status(c.get("email_status"), em, mx_valid)
        if status == "invalid":
            em = ""
            status = "unknown"
        c["email"] = em or None
        c["email_status"] = status
        c["linkedin_url"] = _clean_linkedin(c.get("linkedin_url")) or None
        if c.get("name") or c.get("email") or c.get("linkedin_url"):
            usable.append(c)

    site_info = site_info or {}
    company_li = _clean_linkedin(site_info.get("company_linkedin_url")) or None

    for person in site_info.get("people") or []:
        em = _clean_email(person.get("email"))
        if em and is_boilerplate_email(em):
            em = ""
        status = normalize_email_status(person.get("email_status"), em, mx_valid)
        if status == "invalid":
            em = ""
            status = "unknown"
        li = _clean_linkedin(person.get("linkedin_url")) or None
        nm = person.get("name")
        if not (nm or em or li):
            continue
        if em and any((c.get("email") or "").lower() == em for c in usable):
            continue
        if not em and li and any((c.get("linkedin_url") or "").lower() == li.lower() for c in usable):
            continue
        usable.append({
            "name": nm,
            "title": person.get("title"),
            "email": em or None,
            "email_status": status,
            "linkedin_url": li,
            "provider": person.get("provider") or "site_crawl",
        })

    for em in site_info.get("emails") or []:
        cleaned = _clean_email(em)
        if not cleaned or is_boilerplate_email(cleaned):
            continue
        if any((c.get("email") or "").lower() == cleaned for c in usable):
            continue
        local = cleaned.split("@", 1)[0]
        generic = is_generic_email(cleaned)
        if generic:
            inbox_title = "Recruiting inbox" if local in _RECRUITING_GENERIC_LOCALS else "Company inbox"
        else:
            inbox_title = "Direct contact (site)"
        usable.append({
            "name": None,
            "title": inbox_title,
            "email": cleaned,
            "email_status": normalize_email_status("", cleaned, mx_valid),
            "linkedin_url": None,
            "provider": "site_crawl",
            "is_generic_inbox": generic,
        })

    departments = site_info.get("departments") or ()
    ranked = sorted(
        usable,
        key=lambda c: _candidate_score(c, target_role, departments, prefer_actionable=True),
        reverse=True,
    )

    notes = []
    if mail_provider:
        notes.append(f"mx:{mail_provider}")
    if site_info.get("wikidata_qid"):
        notes.append(f"wikidata:{site_info['wikidata_qid']}")

    if not ranked:
        if site_info.get("spa_likely"):
            notes.append("site_spa")
        notes.append("No contact found across available sources.")
        return {
            "primary_name": None,
            "primary_title": None,
            "primary_email": None,
            "primary_email_type": "none",
            "primary_email_verified": "unknown",
            "primary_linkedin_url": None,
            "company_linkedin_url": company_li,
            "alt_contacts": [],
            "source_provider": None,
            "confidence": "none",
            "notes": " ".join(notes),
        }

    primary = ranked[0]
    alts = []
    seen_keys = {
        (
            (primary.get("name") or "").lower(),
            (primary.get("email") or "").lower(),
            (primary.get("linkedin_url") or "").lower(),
        )
    }
    primary_cat = role_category(primary.get("title", ""))

    # In fuzzy 20-45 or unknown size cases, keep the top contact from the opposite bucket first.
    if is_fuzzy or target_role == "unknown":
        opposite = {"recruiter", "hr"} if primary_cat in {"founder", "exec"} else {"founder", "exec"}
        for c in ranked[1:]:
            if role_category(c.get("title", "")) in opposite:
                key = (
                    (c.get("name") or "").lower(),
                    (c.get("email") or "").lower(),
                    (c.get("linkedin_url") or "").lower(),
                )
                if key not in seen_keys:
                    seen_keys.add(key)
                    alts.append(c)
                    break

    for c in ranked[1:]:
        if len(alts) >= 5:
            break
        key = (
            (c.get("name") or "").lower(),
            (c.get("email") or "").lower(),
            (c.get("linkedin_url") or "").lower(),
        )
        if key in seen_keys:
            continue
        seen_keys.add(key)
        alts.append(c)

    em_type = _email_type(
        primary.get("email"),
        primary.get("title"),
        source_kind=primary.get("source_kind", "provider"),
        name=primary.get("name"),
    )
    verified = primary.get("email_status") or "unknown"
    conf = _compute_confidence(em_type, verified, primary.get("linkedin_url"))

    if primary.get("provider") == "jd_consensus" and primary.get("jd_count"):
        n_jd = primary["jd_count"]
        notes.append(f"jd_consensus ({n_jd} JD{'s' if n_jd != 1 else ''})")
    if is_fuzzy:
        notes.append("Fuzzy headcount (20-45): kept alternate role in alt_contacts.")
    if not primary.get("email") and primary.get("linkedin_url"):
        notes.append("linkedin_only: no verified email found yet.")
    if size_bucket == "unknown":
        notes.append("headcount_unknown")
    if site_info.get("spa_likely") and not primary.get("email") and not primary.get("linkedin_url"):
        notes.append("site_spa")

    compact_alts = [
        {
            "name": c.get("name"),
            "title": c.get("title"),
            "email": c.get("email"),
            "email_status": c.get("email_status"),
            "linkedin_url": c.get("linkedin_url"),
            "provider": c.get("provider"),
        }
        for c in alts
    ]

    return {
        "primary_name": primary.get("name"),
        "primary_title": primary.get("title"),
        "primary_email": primary.get("email"),
        "primary_email_type": em_type,
        "primary_email_verified": verified if primary.get("email") else "unknown",
        "primary_linkedin_url": primary.get("linkedin_url"),
        "company_linkedin_url": company_li,
        "alt_contacts": compact_alts,
        "source_provider": primary.get("provider"),
        "confidence": conf,
        "notes": " ".join(notes) or None,
    }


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
    )
    if resp.status_code != 200:
        return None, None, []
    data = resp.json()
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
    """Return (mx_valid, mail_provider, mx_hosts) via dns.google DoH (with subdomain fallback)."""
    s = session or requests
    try:
        valid, provider, hosts = _query_mx_once(domain, s)
        if valid is False:
            parent = _parent_domain(domain)
            if parent:
                p_valid, p_provider, p_hosts = _query_mx_once(parent, s)
                if p_valid is True:
                    return p_valid, p_provider, p_hosts
        return valid, provider, hosts
    except Exception:
        return None, None, []


def check_mx(domain, session=None):
    """Check MX records via DNS-over-HTTPS (returns True, False, or None on error)."""
    return check_mx_details(domain, session=session)[0]


_DEFAULT_CHECK_MX = check_mx


def _load_robots(base_url, session, safe_hosts=None):
    rp = RobotFileParser()
    robots_url = urljoin(base_url, "/robots.txt")
    _, body = _safe_get(
        session,
        robots_url,
        timeout=(CONNECT_TIMEOUT, 5),
        max_bytes=MAX_ROBOTS_BYTES,
        safe_hosts=safe_hosts,
        allow_plain_text=True,
    )
    if body:
        rp.parse(body.splitlines())
        return rp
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
            )
            if sr.status_code != 200:
                continue
            hits = (sr.json() or {}).get("search") or []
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
            )
            if er.status_code != 200:
                continue
            entities = (er.json() or {}).get("entities") or {}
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
                )
                if pr.status_code == 200:
                    p_ents = (pr.json() or {}).get("entities") or {}
                    for pq in person_qids:
                        p_ent = p_ents.get(pq) or {}
                        p_claims = p_ent.get("claims") or {}
                        if _wikidata_entity_claims(p_claims, "P570"):
                            deceased.add(pq)
                            continue
                        lbl = ((p_ent.get("labels") or {}).get("en") or {}).get("value")
                        if lbl:
                            labels[pq] = lbl.strip()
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
    s = session or requests.Session()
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
    deadline = None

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
            for person in extract_site_people(html, domain=domain, company_name=company_name):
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
            )
            if w_html:
                home_url, home_html, root = w_url, w_html, www_root
    if home_html:
        pages_fetched += 1
        spa_likely = _detect_spa(home_html)
        _ingest_page(home_html, home_url or root)
    deadline = (time.monotonic() + float(deadline_sec)) if deadline_sec and deadline_sec > 0 else None

    def _has_sufficient_signals():
        has_direct = any(not is_generic_email(e) for e in emails) or any(
            p.get("email") for p in people_by_name.values()
        )
        has_li = bool(jsonld_company_lis or company_lis)
        has_hc = jsonld_headcount is not None or site_text_headcount is not None
        return has_direct and has_li and has_hc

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


class CreditTracker:
    """Tracks per-provider monthly API credits in Supabase (or in-memory during dry runs)."""

    def __init__(self, db=None, dry_run=False, limits=None, month=None):
        self.db = db
        self.dry_run = dry_run
        self.month = month or datetime.now(timezone.utc).strftime("%Y-%m")
        self.limits = limits or {
            "apollo": float(os.getenv("APOLLO_MONTHLY_LIMIT", "75") or 75),
            "hunter": float(os.getenv("HUNTER_MONTHLY_LIMIT", "50") or 50),
            "snov": float(os.getenv("SNOV_MONTHLY_LIMIT", "50") or 50),
        }
        self.used = {k: 0.0 for k in self.limits}
        self.last_status = {}
        self.run_spend = defaultdict(float)

    def load(self):
        if self.dry_run or self.db is None:
            return
        try:
            resp = (
                self.db.table("enrichment_api_usage")
                .select("provider,credits_used,monthly_limit,last_status")
                .eq("month", self.month)
                .execute()
            )
            for row in resp.data or []:
                prov = row["provider"]
                self.used[prov] = float(row.get("credits_used") or 0)
                if row.get("last_status"):
                    self.last_status[prov] = row["last_status"]
        except Exception as exc:
            print(f"::warning::Could not load enrichment_api_usage ({type(exc).__name__})")

    def remaining(self, provider):
        return max(0.0, self.limits.get(provider, 0.0) - self.used.get(provider, 0.0))

    def can_spend(self, provider, cost=1.0):
        return self.used.get(provider, 0.0) + cost <= self.limits.get(provider, 0.0)

    def _persist(self, provider):
        if self.dry_run or self.db is None:
            return
        try:
            self.db.table("enrichment_api_usage").upsert(
                {
                    "provider": provider,
                    "month": self.month,
                    "credits_used": round(self.used.get(provider, 0.0), 2),
                    "monthly_limit": round(self.limits.get(provider, 0.0), 2),
                    "last_status": self.last_status.get(provider),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
                on_conflict="provider,month",
            ).execute()
        except Exception as exc:
            print(f"::warning::Could not persist usage for {provider} ({type(exc).__name__})")

    def spend(self, provider, cost=1.0, status="ok"):
        self.used[provider] = self.used.get(provider, 0.0) + cost
        self.run_spend[provider] += cost
        self.last_status[provider] = status
        self._persist(provider)

    def record_status(self, provider, status):
        self.last_status[provider] = status
        self._persist(provider)


class ApolloProvider:
    name = "apollo"
    BASE = "https://api.apollo.io/api/v1"

    def __init__(self, api_key, tracker, session=None):
        self.api_key = (api_key or "").strip()
        self.tracker = tracker
        self.session = session or requests.Session()
        self.disabled = not bool(self.api_key)
        self._health_checked = False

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

    def enrich(self, domain, target_role, is_fuzzy=False):
        """Return (employee_count, company_linkedin_url, candidates)."""
        if not self.check_health():
            return None, None, []
        employee_count = None
        company_li = None
        try:
            org_resp = _request_with_retry(
                "get",
                f"{self.BASE}/organizations/enrich",
                session=self.session,
                params={"domain": domain},
                headers=self._headers(),
                timeout=12,
            )
            if org_resp.status_code in (401, 403):
                self._disable(f"http_{org_resp.status_code}_org")
                return None, None, []
            if org_resp.status_code == 200:
                org = (org_resp.json() or {}).get("organization") or {}
                employee_count = org.get("estimated_num_employees")
                company_li = org.get("linkedin_url")
        except Exception:
            pass

        _, effective_role, fuzzy = classify_size(employee_count)
        role = effective_role if effective_role != "unknown" else target_role
        titles = (
            FOUNDER_TITLES + RECRUITER_FIRST_TITLES[:4]
            if (fuzzy or is_fuzzy or role == "unknown")
            else (FOUNDER_TITLES if role == "founder" else RECRUITER_FIRST_TITLES)
        )

        candidates = []
        try:
            srch = _request_with_retry(
                "post",
                f"{self.BASE}/mixed_people/api_search",
                session=self.session,
                headers=self._headers(),
                json={
                    "q_organization_domains_list": [domain],
                    "person_titles": titles,
                    "per_page": 10,
                },
                timeout=15,
            )
            if srch.status_code in (401, 403):
                self._disable(f"http_{srch.status_code}_search")
                return employee_count, company_li, []
            if srch.status_code != 200:
                self.tracker.record_status(self.name, f"http_{srch.status_code}_search")
                return employee_count, company_li, []
            people = (srch.json() or {}).get("people") or []
        except Exception as exc:
            self.tracker.record_status(self.name, f"search_error_{type(exc).__name__}")
            return employee_count, company_li, []

        for p in people:
            raw_em = p.get("email")
            candidates.append({
                "id": p.get("id"),
                "name": p.get("name") or " ".join(
                    x for x in (p.get("first_name"), p.get("last_name")) if x
                ).strip() or None,
                "title": p.get("title"),
                "email": raw_em if raw_em and "email_not_unlocked" not in str(raw_em) else None,
                "email_status": p.get("email_status"),
                "linkedin_url": p.get("linkedin_url"),
                "provider": self.name,
            })

        # Reveal email only for the top ranked candidate (1 credit) when missing.
        candidates.sort(key=lambda c: _candidate_score(c, role), reverse=True)
        for cand in candidates[:2]:
            if cand.get("email"):
                break
            if not self.tracker.can_spend(self.name, 1.0):
                self.tracker.record_status(self.name, "budget_exhausted")
                break
            payload = {"domain": domain, "reveal_personal_emails": False}
            if cand.get("id"):
                payload["id"] = cand["id"]
            if cand.get("name"):
                payload["name"] = cand["name"]
            if cand.get("linkedin_url"):
                payload["linkedin_url"] = cand["linkedin_url"]
            try:
                mresp = _request_with_retry(
                    "post",
                    f"{self.BASE}/people/match",
                    session=self.session,
                    headers=self._headers(),
                    json=payload,
                    timeout=15,
                )
                if mresp.status_code in (401, 403):
                    self._disable(f"http_{mresp.status_code}_match")
                    break
                if mresp.status_code == 200:
                    person = (mresp.json() or {}).get("person") or {}
                    email = person.get("email")
                    if email and "email_not_unlocked" not in str(email):
                        cand["email"] = email
                        cand["email_status"] = person.get("email_status")
                        cand["linkedin_url"] = cand.get("linkedin_url") or person.get("linkedin_url")
                        cand["title"] = cand.get("title") or person.get("title")
                        cand["name"] = cand.get("name") or person.get("name")
                        self.tracker.spend(self.name, 1.0, "ok")
                        break
            except Exception:
                continue

        return employee_count, company_li, candidates


class HunterProvider:
    name = "hunter"
    BASE = "https://api.hunter.io/v2"

    def __init__(self, api_key, tracker, session=None):
        self.api_key = (api_key or "").strip()
        self.tracker = tracker
        self.session = session or requests.Session()
        self.disabled = not bool(self.api_key)

    def enrich(self, domain):
        """Return list of candidate dicts. Costs 1 credit only when emails are returned."""
        if self.disabled:
            return []
        if not self.tracker.can_spend(self.name, 1.0):
            self.tracker.record_status(self.name, "budget_exhausted")
            return []
        try:
            resp = _request_with_retry(
                "get",
                f"{self.BASE}/domain-search",
                session=self.session,
                params={"domain": domain, "limit": 10, "api_key": self.api_key},
                timeout=15,
            )
            if resp.status_code in (401, 403):
                self.disabled = True
                self.tracker.record_status(self.name, f"http_{resp.status_code}")
                return []
            if resp.status_code == 429:
                self.tracker.record_status(self.name, "http_429")
                return []
            if resp.status_code != 200:
                self.tracker.record_status(self.name, f"http_{resp.status_code}")
                return []
            data = (resp.json() or {}).get("data") or {}
        except Exception as exc:
            self.tracker.record_status(self.name, f"error_{type(exc).__name__}")
            return []

        raw_emails = data.get("emails") or []
        if raw_emails:
            self.tracker.spend(self.name, 1.0, "ok")
        else:
            self.tracker.record_status(self.name, "ok_empty")

        out = []
        for item in raw_emails:
            name = " ".join(x for x in (item.get("first_name"), item.get("last_name")) if x).strip() or None
            verif = (item.get("verification") or {}).get("status")
            out.append({
                "name": name,
                "title": item.get("position"),
                "email": item.get("value"),
                "email_status": verif,
                "linkedin_url": item.get("linkedin"),
                "provider": self.name,
            })
        return out

    def verify_email(self, email):
        """Verify a single email via Hunter /v2/email-verifier (0.5 credit, budget-gated)."""
        cleaned = _clean_email(email)
        if self.disabled or not cleaned:
            return None
        if not self.tracker.can_spend(self.name, 0.5):
            self.tracker.record_status(self.name, "budget_exhausted")
            return None
        try:
            resp = _request_with_retry(
                "get",
                f"{self.BASE}/email-verifier",
                session=self.session,
                params={"email": cleaned, "api_key": self.api_key},
                timeout=15,
            )
            if resp.status_code in (401, 403):
                self.disabled = True
                self.tracker.record_status(self.name, f"http_{resp.status_code}_verify")
                return None
            if resp.status_code == 429:
                self.tracker.record_status(self.name, "http_429_verify")
                return None
            if resp.status_code != 200:
                self.tracker.record_status(self.name, f"http_{resp.status_code}_verify")
                return None
            status = (((resp.json() or {}).get("data") or {}).get("status") or "").strip().lower()
        except Exception as exc:
            self.tracker.record_status(self.name, f"verify_error_{type(exc).__name__}")
            return None
        self.tracker.spend(self.name, 0.5, "ok")
        return status or None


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

    def enrich(self, domain):
        if self.disabled:
            return None, []
        if not self.tracker.can_spend(self.name, 1.0):
            self.tracker.record_status(self.name, "budget_exhausted")
            return None, []
        token = self._get_token()
        if not token:
            return None, []
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            start = _request_with_retry(
                "post",
                f"{self.BASE}/v2/domain-search/start",
                session=self.session,
                headers=headers,
                json={"domain": domain},
                timeout=15,
            )
            if start.status_code in (401, 403):
                self.disabled = True
                self.tracker.record_status(self.name, f"http_{start.status_code}_start")
                return None, []
            if start.status_code not in (200, 201, 202):
                self.tracker.record_status(self.name, f"http_{start.status_code}_start")
                return None, []
            task_hash = (start.json() or {}).get("task_hash")
            if not task_hash:
                return None, []

            payload = {}
            for _ in range(4):
                res = _request_with_retry(
                    "get",
                    f"{self.BASE}/v2/domain-search/result/{task_hash}",
                    session=self.session,
                    max_retries=1,
                    headers=headers,
                    timeout=15,
                )
                if res.status_code in (401, 403):
                    self.disabled = True
                    self.tracker.record_status(self.name, f"http_{res.status_code}_result")
                    return None, []
                if res.status_code == 200:
                    body = res.json() or {}
                    if body.get("status") != "in_progress":
                        payload = body
                        break
                time.sleep(1.5)
        except Exception as exc:
            self.tracker.record_status(self.name, f"error_{type(exc).__name__}")
            return None, []

        data = payload.get("data") or payload
        emails = data.get("emails") or []
        headcount = _parse_int_count(data.get("company_size") or data.get("employees"))

        if emails:
            self.tracker.spend(self.name, 1.0, "ok")
        else:
            self.tracker.record_status(self.name, "ok_empty")

        out = []
        for item in emails:
            name = " ".join(
                x for x in (
                    item.get("firstName") or item.get("first_name"),
                    item.get("lastName") or item.get("last_name"),
                ) if x
            ).strip() or None
            source_page = str(item.get("source_page") or "")
            out.append({
                "name": name,
                "title": item.get("position"),
                "email": item.get("email") or item.get("value"),
                "email_status": item.get("status"),
                "linkedin_url": source_page if "linkedin.com" in source_page else None,
                "provider": self.name,
            })
        return headcount, out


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
                params={"api_key": hunter_key},
                timeout=10,
            )
            ok = resp.status_code == 200
            entry = {"configured": True, "ok": ok, "status": "ok" if ok else f"http_{resp.status_code}"}
            if ok:
                reqs = (((resp.json() or {}).get("data") or {}).get("requests") or {}).get("searches") or {}
                if reqs.get("available") is not None:
                    entry["searches_available"] = reqs["available"]
            results["hunter"] = entry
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


def _fetch_all_rows(query_builder, page_size=1000):
    rows = []
    offset = 0
    while True:
        page = query_builder().range(offset, offset + page_size - 1).execute().data or []
        rows.extend(page)
        if len(page) < page_size:
            break
        offset += page_size
    return rows


def load_live_jobs(db, days=30):
    def _q():
        q = (
            db.table("jobs_uploadable_wp")
            .select("source_table,job_id,company_name,company_website,department,published_at")
            .order("source_table")
            .order("job_id")
        )
        if days and days > 0:
            cutoff = (date.today() - timedelta(days=days)).isoformat()
            q = q.gte("published_at", cutoff)
        return q

    return _fetch_all_rows(_q)


def load_existing_company_contacts(db):
    rows = _fetch_all_rows(
        lambda: db.table("company_contacts")
        .select("domain,enriched_at,manual_override,employee_count,primary_email,primary_linkedin_url")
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
            rows = (
                db.table(table)
                .select("id,original_description")
                .in_("id", chunk)
                .execute()
                .data
                or []
            )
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
        dt = datetime.fromisoformat(str(enriched_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (now - dt) >= timedelta(days=refresh_days)
    except ValueError:
        return True


def _should_process_domain(
    existing,
    refresh_days,
    now,
    *,
    only_missing_headcount=False,
    only_missing_contacts=False,
):
    if existing and existing.get("manual_override"):
        return False
    if only_missing_headcount or only_missing_contacts:
        if not existing:
            return True
        needs_hc = existing.get("employee_count") is None
        needs_contact = not (existing.get("primary_email") or existing.get("primary_linkedin_url"))
        if only_missing_headcount and only_missing_contacts:
            return needs_hc or needs_contact
        if only_missing_headcount:
            return needs_hc
        return needs_contact
    return _is_stale(existing, refresh_days, now)


def write_csv(rows, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            alts = row.get("alt_contacts") or []
            out = dict(row)
            out["alt_contacts_count"] = len(alts)
            out["alt_contacts_json"] = json.dumps(alts, ensure_ascii=False)
            writer.writerow(out)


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
                        session=session,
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
    return mx_valid, mail_provider, site_info, wikidata_info, errors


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

    employee_count = site_info.get("employee_count")
    headcount_source = site_info.get("headcount_source")
    # Headcount precedence: apollo > jsonld > wikidata > snov > site_text
    if wikidata_info.get("employee_count") is not None and headcount_source in (None, "site_text"):
        employee_count = int(wikidata_info["employee_count"])
        headcount_source = "wikidata"
    size_bucket, target_role, is_fuzzy = classify_size(employee_count)

    # Smart credit gating: never spend domain-search credits when jd_consensus already has a direct email.
    has_jd_direct = mx_valid is not False and any(
        c.get("provider") == "jd_consensus"
        and c.get("email")
        and not is_generic_email(c["email"])
        and not is_boilerplate_email(c["email"])
        for c in candidates
    )

    if not has_jd_direct and apollo and not apollo.disabled:
        try:
            emp, ap_li, ap_cands = apollo.enrich(domain, target_role, is_fuzzy=is_fuzzy)
            if emp is not None:
                employee_count = int(emp)
                headcount_source = "apollo"
            if ap_li and not site_info.get("company_linkedin_url"):
                site_info["company_linkedin_url"] = ap_li
            candidates.extend(ap_cands)
        except Exception as exc:
            errors.append(f"apollo:{type(exc).__name__}")

    size_bucket, target_role, is_fuzzy = classify_size(employee_count)

    def _has_direct():
        if mx_valid is False:
            return False
        return any(
            c.get("email") and not is_generic_email(c["email"]) and not is_boilerplate_email(c["email"])
            for c in candidates + (site_info.get("people") or [])
        )

    if not _has_direct() and hunter and not hunter.disabled:
        try:
            candidates.extend(hunter.enrich(domain))
        except Exception as exc:
            errors.append(f"hunter:{type(exc).__name__}")

    if not _has_direct() and snov and not snov.disabled:
        try:
            snov_emp, snov_cands = snov.enrich(domain)
            if snov_emp and headcount_source in (None, "site_text"):
                employee_count = int(snov_emp)
                headcount_source = "snov"
                size_bucket, target_role, is_fuzzy = classify_size(employee_count)
            candidates.extend(snov_cands)
        except Exception as exc:
            errors.append(f"snov:{type(exc).__name__}")

    picked = select_company_contact(
        size_bucket=size_bucket,
        target_role=target_role,
        is_fuzzy=is_fuzzy,
        candidates=candidates,
        site_info=site_info,
        mx_valid=mx_valid,
        mail_provider=mail_provider,
    )

    # Optional Hunter /v2/email-verifier (0.5 credit) to upgrade mx_valid direct emails.
    if (
        hunter
        and not hunter.disabled
        and picked.get("primary_email")
        and picked.get("primary_email_verified") == "mx_valid"
        and picked.get("primary_email_type")
        in {"founder_or_exec", "hiring_manager_jd", "recruiting_hr", "direct_named"}
        and picked.get("source_provider") in {"site_crawl", "jd_consensus"}
    ):
        verif_raw = hunter.verify_email(picked["primary_email"])
        if verif_raw:
            new_status = normalize_email_status(verif_raw, picked["primary_email"], mx_valid)
            picked["primary_email_verified"] = new_status
            picked["confidence"] = _compute_confidence(
                picked["primary_email_type"], new_status, picked.get("primary_linkedin_url")
            )
            tag = f"hunter_verify:{verif_raw}"
            picked["notes"] = f"{picked['notes']} {tag}" if picked.get("notes") else tag

    now_iso = datetime.now(timezone.utc).isoformat()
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
        parsed = urlparse(str(j.get("company_website") or "").strip())
        clean_site = f"{parsed.scheme or 'https'}://{parsed.netloc or dom}"
        g = groups.setdefault(
            dom,
            {
                "company_name": (j.get("company_name") or dom).strip(),
                "company_website": clean_site,
                "source_table": j.get("source_table"),
                "jobs_30d": 0,
                "departments": set(),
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
    summary_out="",
    max_workers=DEFAULT_MAX_WORKERS,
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
    groups, skipped_no_domain = group_jobs_by_domain(jobs, today=today)
    descs_map = _normalize_raw_descs(raw_descs)
    existing_map = _normalize_existing(existing)

    # Step 1: JD-first free extraction for all live jobs.
    jd_rows = []
    for j in jobs:
        raw = descs_map.get((j.get("source_table"), j.get("job_id")), "")
        dom = company_domain(j.get("company_website")) or None
        extracted = extract_jd_contacts(raw, comp_domain=dom or "")
        if extracted:
            jd_rows.append({
                "source_table": j["source_table"],
                "job_id": j["job_id"],
                "domain": dom,
                "updated_at": now.isoformat(),
                **extracted,
            })

    if jd_rows and not dry_run and db is not None:
        for i in range(0, len(jd_rows), 200):
            try:
                db.table("job_contacts").upsert(
                    jd_rows[i : i + 200], on_conflict="source_table,job_id"
                ).execute()
            except Exception as exc:
                print(f"::warning::Failed to upsert job_contacts chunk ({type(exc).__name__})")

    jd_by_domain = build_jd_consensus_candidates(jd_rows)

    # Step 2: Parallel free checks (MX + site crawl + Wikidata) for new/stale/missing domains.
    todo = [
        (dom, info)
        for dom, info in sorted(groups.items(), key=lambda kv: (-kv[1]["jobs_30d"], kv[0]))
        if _should_process_domain(
            existing_map.get(dom),
            refresh_days,
            now,
            only_missing_headcount=only_missing_headcount,
            only_missing_contacts=only_missing_contacts,
        )
    ]
    skipped_fresh = len(groups) - len(todo)
    if limit and limit > 0:
        todo = todo[:limit]

    workers = max(1, min(int(max_workers or DEFAULT_MAX_WORKERS), 12))
    free_results = {}
    if todo:
        if workers == 1 or len(todo) == 1:
            for dom, info in todo:
                free_results[dom] = _fetch_free_signals(
                    dom, info, skip_site_crawl=skip_site_crawl, skip_wikidata=skip_wikidata
                )
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(todo))) as pool:
                future_map = {
                    pool.submit(
                        _fetch_free_signals, dom, info, skip_site_crawl, skip_wikidata
                    ): dom
                    for dom, info in todo
                }
                for fut in concurrent.futures.as_completed(future_map):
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

    # Step 3: Sequential paid waterfall (strictly main-thread for CreditTracker safety).
    results = []
    mail_providers = Counter()
    upsert_errors = 0
    wikidata_hits = 0
    spa_detected = 0
    for dom, info in todo:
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
        )
        results.append(row)
        if not dry_run and db is not None:
            try:
                db.table("company_contacts").upsert(row, on_conflict="domain").execute()
            except Exception as exc:
                upsert_errors += 1
                err_tag = f"upsert:{type(exc).__name__}"
                row["last_error"] = f"{row['last_error']}; {err_tag}" if row.get("last_error") else err_tag
                print(f"::warning::Failed to upsert company_contacts for {dom} ({type(exc).__name__})")

    if csv_out:
        write_csv(results, csv_out)

    direct_types = {"founder_or_exec", "hiring_manager_jd", "recruiting_hr", "direct_named"}
    summary = {
        "generated_at": now.isoformat(),
        "dry_run": bool(dry_run),
        "live_jobs": len(jobs),
        "unique_domains": len(groups),
        "skipped_no_domain": skipped_no_domain,
        "skipped_fresh_or_override": skipped_fresh,
        "jd_contacts_found": len(jd_rows),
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
        "hunter_verifications": sum(
            1 for r in results if "hunter_verify:" in str(r.get("notes") or "")
        ),
        "confidence": dict(Counter(r["confidence"] for r in results)),
        "email_types": dict(Counter(r["primary_email_type"] for r in results)),
        "email_verified": dict(Counter(r["primary_email_verified"] for r in results)),
        "providers": dict(Counter(r["source_provider"] or "none" for r in results)),
        "size_buckets": dict(Counter(r["size_bucket"] for r in results)),
        "mx_valid": dict(Counter(str(r["mx_valid"]) for r in results)),
        "upsert_errors": upsert_errors,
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
    days=30,
    refresh_days=DEFAULT_REFRESH_DAYS,
    limit=0,
    skip_site_crawl=False,
    skip_wikidata=False,
    only_missing_headcount=False,
    only_missing_contacts=False,
    dry_run=True,
    csv_out="",
    summary_out="",
    max_workers=DEFAULT_MAX_WORKERS,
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
    filtered_jobs = list(jobs or [])
    if days and days > 0:
        cutoff = (today - timedelta(days=days)).isoformat()
        filtered_jobs = [
            j for j in filtered_jobs if str(j.get("published_at") or "")[:10] >= cutoff
        ]

    if tracker is None and (use_providers or apollo or hunter or snov):
        tracker = CreditTracker(db=None, dry_run=True)
    if use_providers:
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
        summary_out=summary_out,
        max_workers=max_workers,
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

    now = datetime.now(timezone.utc)
    jobs = load_live_jobs(db, days=args.days)
    existing = load_existing_company_contacts(db)
    raw_descs = load_raw_descriptions(db, jobs)

    tracker = CreditTracker(db=db, dry_run=args.dry_run)
    tracker.load()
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
    p = argparse.ArgumentParser(description="Enrich live GFI jobs with founder/recruiter contacts.")
    p.add_argument("--days", type=int, default=30, help="Lookback window in days (0 = all live jobs)")
    p.add_argument("--refresh-days", type=int, default=DEFAULT_REFRESH_DAYS)
    p.add_argument("--limit", type=int, default=0, help="Max domains to process (0 = no cap)")
    p.add_argument("--max-workers", type=int, default=DEFAULT_MAX_WORKERS, help="Parallel free-check workers (1-12)")
    p.add_argument("--dry-run", action="store_true", help="Do not write anything to Supabase")
    p.add_argument("--skip-site-crawl", action="store_true", help="Skip crawling company websites")
    p.add_argument("--skip-wikidata", action="store_true", help="Skip free Wikidata company enrichment")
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
    p.add_argument("--csv-out", default="", help="Write processed company rows to CSV path")
    p.add_argument("--summary-out", default="", help="Write JSON run summary to path")
    p.add_argument("--smoke-test", action="store_true", help="Validate configured API keys without spending credits")
    return p.parse_args(argv)


if __name__ == "__main__":
    run_pipeline(parse_args())
