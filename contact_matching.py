"""Contact evidence and routing. No network calls or database access."""

import re
import unicodedata
from collections import defaultdict
from urllib.parse import unquote, urlparse

from bs4 import BeautifulSoup

FUZZY_MIN_EMPLOYEES = 20
FUZZY_MAX_EMPLOYEES = 45

_SECOND_LEVEL_TLDS = {"co", "org", "net", "gov", "ac", "edu", "com"}

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}\b")
_OBFUSCATED_AT_BRACKET = r"[\[\(\{<]\s*(?:at|ät|@)\s*[\]\)\}>]"
_OBFUSCATED_DOT_BRACKET = r"[\[\(\{<]\s*(?:dot|punkt|\.)\s*[\]\)\}>]"
_OBFUSCATED_EMAIL_RE = re.compile(
    rf"\b([A-Za-z0-9][A-Za-z0-9._%+\-]{{0,63}})"
    rf"(?: ?{_OBFUSCATED_AT_BRACKET} ?| (?:AT|ät) |@)"
    rf"([A-Za-z0-9\-]+(?:(?: ?{_OBFUSCATED_DOT_BRACKET} ?| (?:DOT|punkt) | ?\. ?)[A-Za-z0-9\-]+)*"
    rf"(?: ?{_OBFUSCATED_DOT_BRACKET} ?| (?:DOT|punkt) | ?\. ?)[A-Za-z]{{2,12}})\b"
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
    r"([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'’\-]{1,24}"
    r"(?:\s+(?:van|de|von|da|di|der|den|bin|al|la|[A-Z]\.|[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'’\-]{1,24})){1,2})\b"
)
_INLINE_ROLE_NAME_RE = re.compile(
    r"\b(?:managing\s+director|gesch[aä]ftsf[uü]hrer(?:in)?|chief\s+executive(?:\s+officer)?|"
    r"co[\s\-]?founder(?:\s*&\s*ceo)?|founder(?:\s*&\s*ceo)?|head\s+of\s+talent|"
    r"talent\s+acquisition(?:\s+manager|\s+lead)?|recruiter|hr\s+manager|head\s+of\s+hr|"
    r"head\s+of\s+people)\s*[:\-–—]\s*([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'\-]+"
    r"(?:\s+(?:[A-Z]\.|van|de|von|da|di|der|bin|al|[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'\-]+)){1,3})\b",
    re.I,
)
_PERSON_PART = (
    r"(?:(?:Mc|Mac|De|La|Van|Fitz)[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]+"
    r"|[A-ZÀ-ÖØ-Þ](?:[a-zà-öø-ÿ]+|(?=['’\-]))"
    r"(?:['’\-][A-ZÀ-ÖØ-Þa-zà-öø-ÿ][a-zà-öø-ÿ]*)*)"
)
_PERSON_TOKEN_RE = re.compile(rf"^{_PERSON_PART}$")
_INITIAL_TOKEN_RE = re.compile(r"^[A-ZÀ-ÖØ-Þ]\.?$")
_MIDDLE_PARTICLES = {"van", "de", "von", "da", "di", "der", "den", "bin", "al", "la"}
_NON_NAME_PHRASES = frozenset({
    "read more", "learn more", "view more", "find out", "home page", "read our",
    "meet our", "green energy", "green power", "power grid", "smart grid",
    "our story", "success story", "contact page", "more info", "meet team",
    "job description", "role description", "position description", "job overview",
    "role overview", "job summary", "role summary", "job details", "role details",
    "job title", "role title", "job posting", "about role", "about job",
    "open position", "open positions",
})
_NON_NAME_WORDS = {
    "our", "the", "and", "for", "with", "about", "team",
    "view", "learn", "bio", "profile", "contact", "email", "click", "join", "careers",
    "jobs", "head", "chief", "director", "manager", "founder", "co-founder", "ceo",
    "cto", "coo", "cfo", "vp", "lead", "senior", "junior", "talent", "people",
    "human", "resources", "recruiter", "recruiting", "recruitment", "hiring",
    "company", "privacy", "policy", "terms", "cookie", "cookies", "home",
    "blog", "news", "press", "india", "delhi", "mumbai", "bangalore", "bengaluru",
    "global", "climate", "energy", "solar", "impact", "sustainability",
    "sustainable", "carbon", "water", "grid", "ventures", "capital", "labs",
    "tech", "technologies", "solutions", "services", "partners", "group", "inc",
    "ltd", "llc", "pvt", "gmbh", "follow", "linkedin", "twitter", "get", "touch",
    "reach", "send", "apply", "open", "roles", "positions", "all", "rights",
    "reserved", "copyright", "board", "advisor", "advisors", "investor", "investors",
    "engineering", "operations", "marketing", "sales", "finance", "legal", "product",
    "design", "growth", "strategy", "data", "science", "office", "hq", "berlin",
    "london", "munich", "hamburg", "zurich", "europe", "asia", "america", "world",
    "we", "you", "your", "us", "hello", "welcome", "why", "how", "what", "who",
    "work", "life", "culture", "mission", "vision", "values", "awards",
    "faq", "support", "help", "impressum", "datenschutz", "karriere", "kontakt",
    "early", "career", "process", "sensible", "federal", "corporate", "development",
    "united", "states", "middle", "osaka", "gas", "electric", "electro",
    "automotive", "mobility", "robotics", "foundation", "initiative", "institute",
    "academy", "program", "programme", "department", "division", "sector", "region",
    "apac", "emea", "amea", "latam", "usa", "uk", "eu", "finland", "sweden", "germany",
    "france", "vietnam", "japan", "china", "australia", "canada", "ireland", "africa",
    "pacific", "atlantic", "international", "national", "center", "centre", "council",
    "alliance", "network", "nexus", "forum", "summit", "leadership", "trust",
    "society", "zero", "waste", "clean", "digital", "cyber", "cloud", "quantum",
    "enterprise", "commercial", "industrial", "consumer", "retail", "products", "systems",
    "platform", "analytics", "research", "insights", "stories", "events", "projects",
    "reports", "opportunities", "overview", "summary", "environment",
    "description", "vacancy", "vacancies", "responsibilities", "requirements",
    "qualifications", "eligibility", "disclaimer", "posting",
    "battery", "storage", "hydrogen", "nuclear", "thermal", "biomass", "recycling",
    "circular", "rewards", "total", "compensation", "benefits",
}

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
    "recruiter", "recruiters", "ta", "manager", "hiringmanager", "humanresources",
    "talentacquisition", "applications", "application", "resumes", "cv", "hrteam",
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
    r"\b(?:co[\s\-]?founder|founder|founding\s+partner|"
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
    r"\b(?:hr|hrbp|human\s+resources|people\s*(?:&|and)\s*culture|talent (?:management|operations)|"
    r"head of people|people (?:ops|operations|partner|lead|director|manager)|chief people officer|"
    r"personalleiter(?:in)?)\b",
    re.I,
)
_DEPT_HEAD_RE = re.compile(
    r"\b(?:head|svp|evp|vice\s+president|v[.]?p|director|manager|team\s+lead(?:er)?|"
    r"(?:marknads|försäljnings|ekonomi|produkt|drifts|it-|avdelnings|enhets|grupp|sektions|"
    r"affärsområdes|områdes|projekt|bygg|konstruktions|el|miljö|hållbarhets|produktions|"
    r"kvalitets|inköps|teknik)chef|"
    r"chief\s+(?!executive\b)\w+\s+officer|cto|coo|cfo|cmo|cio|cpo|cso|ciso|cro|clo)\b",
    re.I,
)
_EXCLUDED_ROLE_RE = re.compile(
    r"\b(?:former(?!\s+[^,.;]{1,40},\s*now\b)|ex[\-\s]|retired|late|"
    r"investor(?!\s+relations?)|advisor|advisory|board\s+observer|"
    r"mentor|testimonial|customer(?!\s+(?:success|support|service|experience))|"
    r"client(?!\s+(?:solutions?|delivery|services?|success|partnerships?|relations?|experience))|"
    r"venture\s+capitalist|vc|invests?\s+in|"
    r"portfolio\s+founder|speaker|panelist|keynote|author\s+of|featured\s+in|"
    r"recruitment\s+process)\b",
    re.I,
)
_HR_LEADER_RE = re.compile(
    r"\b(?:chief\s+people\s+officer|chro|(?:head|vp|vice\s+president|director|svp|evp)\s+(?:of\s+)?"
    r"(?:people|hr|human\s+resources|talent(?:\s+acquisition)?)|"
    r"(?:people|hr|human\s+resources)\s+(?:director|head|vp)|personalleiter(?:in)?)\b",
    re.I,
)
_IC_MANAGER_RE = re.compile(
    r"^(?:(?:senior|sr\.?|junior|jr\.?|key|global|regional|enterprise|strategic|associate|staff)\s+)*"
    r"(?:account|product|project|program|customer\s+success|client|engagement|delivery|case|"
    r"community|social\s+media|content|brand|event|office|store)\s+manager\b",
    re.I,
)

_NORM_BOILERPLATE_LOCALS = {re.sub(r"[._+\-]", "", x) for x in _BOILERPLATE_LOCALS}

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

def _matches_company_email_domain(email_domain, comp_domain):
    # A matching brand on a different TLD is a separate registrant.
    if not comp_domain or _is_same_or_subdomain(email_domain, comp_domain):
        return True
    return (
        comp_domain.split(".", 1)[0] in {"careers", "jobs", "corporate", "hr", "talent", "people"}
        and email_domain == _parent_domain(comp_domain)
    )

def _is_same_or_subdomain(host, domain):
    h = _host_without_www(host)
    d = _host_without_www(domain)
    return bool(h and d and (h == d or h.endswith("." + d)))

def _clean_email(raw):
    email = unquote(str(raw or "")).strip().strip(".,;:()[]<>\"'").lower()
    if email.startswith("mailto:"):
        email = email[7:].split("?", 1)[0].strip()
    if len(email) > 254 or ".." in email or not _EMAIL_RE.fullmatch(email):
        return ""
    local, dom = email.split("@", 1)
    if len(local) > 64 or local.endswith(".") or any(
        len(label) > 63 or label.startswith("-") or label.endswith("-") for label in dom.split(".")
    ):
        return ""
    if any(ch.isspace() for ch in email):
        return ""
    if any(dom.endswith(ext) for ext in _INVALID_EMAIL_TLDS):
        return ""
    if dom in _PLACEHOLDER_DOMAINS or dom.endswith(".example.com") or "email_not_unlocked" in local:
        return ""
    if re.match(r"^(?:no[\-_]?reply|do[\-_]?not[\-_]?reply)", local):
        return ""
    return email


def _deobfuscate_line(text):
    """Replace obfuscated email tokens like 'name [at] domain [dot] com' inline."""
    if not text:
        return ""
    collapsed = re.sub(r"[ \t\r\f\v\u00a0]+", " ", text)
    if len(collapsed) > 4096:
        return text

    def _rebuild(match):
        # A literal mailbox ending a sentence is already complete. Do not
        # turn "name@company.com. Please" into "name@company.com.Please".
        if _EMAIL_RE.match(match[0]) and re.search(r"\.\s+[A-Z][a-z]+\b", match[0]):
            return match[0]
        local = match.group(1).strip(" .")
        dom_raw, *suffix = re.split(r"(?=\.\s+[A-Z][a-z]+\b)", match.group(2), maxsplit=1)
        dom = re.sub(rf"\s*{_OBFUSCATED_DOT_BRACKET}\s*", ".", dom_raw)
        dom = re.sub(r"\s+(?:dot|punkt)\s+", ".", dom, flags=re.I)
        dom = re.sub(r"\s*\.\s*", ".", dom).strip(" .")
        candidate = f"{local}@{dom}"
        return candidate + "".join(suffix) if _clean_email(candidate) else match.group(0)

    out = _OBFUSCATED_EMAIL_RE.sub(_rebuild, collapsed)
    out = _OBFUSCATED_PLAIN_WORD_RE.sub(_rebuild, out)
    return text if out == collapsed else out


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
    u = str(url or "").strip().rstrip(").,;:\"'")
    if not u.startswith(("http://", "https://")):
        return ""
    try:
        parsed = urlparse(u)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return ""
    path = parsed.path.rstrip("/")
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2 or parts[0] not in {"in", "company"}:
        return ""
    slug = parts[1]
    if not re.fullmatch(r"[A-Za-z0-9\-_%]{1,128}", slug):
        return ""
    if slug.lower() in {"example", "linkedin", "your-profile", "company"}:
        return ""
    return f"https://www.linkedin.com/{parts[0]}/{slug}"


def _looks_like_person_name(raw_name, brand_tokens=(), *, allow_single_token=False):
    name = re.sub(r"\s+", " ", str(raw_name or "")).strip(" .,;:|—–-")
    min_len = 2 if allow_single_token else 4
    if not (min_len <= len(name) <= 50):
        return False
    low_name = name.casefold()
    if low_name in _NON_NAME_PHRASES:
        return False
    tokens = name.split(" ")
    brand_set = {b.lower() for b in brand_tokens if len(b) >= 4}
    if allow_single_token and len(tokens) == 1:
        tok = tokens[0]
        low = tok.lower().rstrip(".")
        return (
            2 <= len(low) <= 28
            and role_category(name) == "other"
            and low not in _NON_NAME_WORDS
            and low not in _GENERIC_LOCALS
            and low not in brand_set
            and bool(_PERSON_TOKEN_RE.match(tok))
        )
    if not (2 <= len(tokens) <= 4):
        return False
    if role_category(name) != "other":
        return False
    full_tokens = 0
    for idx, tok in enumerate(tokens):
        low = tok.lower().rstrip(".")
        if low in _NON_NAME_WORDS:
            return False
        if brand_set and low in brand_set:
            return False
        if idx > 0 and idx < len(tokens) - 1 and (low in _MIDDLE_PARTICLES or _INITIAL_TOKEN_RE.fullmatch(tok)):
            continue
        if _INITIAL_TOKEN_RE.fullmatch(tok) and (idx == 0 or idx == len(tokens) - 1):
            continue
        if not (2 <= len(tok) <= 28) or not _PERSON_TOKEN_RE.match(tok):
            return False
        full_tokens += 1
    return full_tokens >= 1 and (full_tokens >= 2 or len(tokens) == 2 and any(len(t.rstrip(".")) >= 3 for t in tokens))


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


# A role is evidence only in the contact block containing that address. A role
# mentioned in responsibilities, or next to another address, is not evidence.
_MANAGER_RE = re.compile(
    r"\b(?:hiring\s+manager|recruiting\s+manager\s+for\s+this\s+role|"
    r"rekryterande\s+chef|din (?:framtida|närmaste) chef(?=\s*[:–-])|your (?:future |direct )?(?:line manager|supervisor)(?=\s*(?:is |[:–-]))|rekrytoiva\s+esihenkilö|rekryterende\s+leder)\b", re.I,
)
_REPORTS_RE = re.compile(r"\breport(?:s|ing)?\s+(?:directly\s+)?to\b", re.I)
_JD_RECRUITER_RE = re.compile(
    r"\b(?:recruit(?:er|ment|ing)|talent\s+acquisition|hr|ta\s+(?:contact|partner)|human resources|"
    r"rekryterings\w*|rekryterare|rekrytointi\w*|rekrutterings\w*|personalreferent\w*|talent advisor|people partner)\b", re.I,
)
_JOB_LEAD_RE = re.compile(
    r"\b(?:[\w-]+chef|[\w-]+leder|[\w-]+päällikkö|director|manager|head of|team ?lead(?:er)?|group managar)\b", re.I,
)
_RESTRICTED_RE = re.compile(
    r"(?:no\s+(?:recruitment\s+)?agencies|(?:not to be contacted|do not (?:accept|contact)|"
    r"refrain from|no unsolicited|not interested).{0,90}(?:agenc|staffing|recruit|sales)|"
    r"undanber|undanbedes|ei (?:henkilöstö|rekrytointi)palvelu)", re.I,
)
_NAME_SEQUENCE_RE = re.compile(
    rf"\b{_PERSON_PART}(?:\s+(?:{_PERSON_PART}|"
    r"[A-Z]\.|van|de|von|da|di|der|den|bin|al|la)){1,4}\b"
)
_REPORTING_TITLE_RE = re.compile(
    r"(?i:(?:(?:the|our)\s+)?(?:(?:regional|global|group|country|business unit|senior)\s+)?(?:head of|director of|manager of|VP of|VP|chief|associate director|"
    r"director|partner|CTO|CEO|CFO|COO|(?:[A-Z][\w/-]* ){1,3}manager))\b"
    r"(?:[ ,]+(?:[A-Z][\w/-]*(?:['’][A-Za-z][\w/-]*)*|and|of|&)){0,6}"
)
_REPORTING_GEO_TAIL_RE = re.compile(
    r"\b(?:nordics?|dach|benelux|emea|apac|latam|america|europe|asia|africa|"
    r"york|zealand|francisco|angeles|kingdom|states)\b",
    re.I,
)


_FUNCTION_TITLE = re.compile(
    r"\b(?:(?:regional|global|group|country|senior) )?"
    r"(?:(?:head|director|manager|vp) of )?"
    r"(?:(?:electrical|civil|mechanical|software|structural|power systems|process|project) )?"
    r"(?:engineering|sales|marketing|operations|finance|sustainability|supply chain|legal|"
    r"data|design|IT|procurement|construction|product|maintenance|production|quality)"
    r"(?: (?:manager|director|team lead|head))?\b", re.I,
)


def _strip_trailing_reports_clause(context, contact_name=None):
    """Drop a subordinate ', reporting to <Role>' suffix belonging to a preceding titled lead."""
    match = re.search(r"[,(\s–—\-]+\breport(?:s|ing)?\s+(?:directly\s+)?to\b", context, re.I)
    if not match:
        return context
    before = context[:match.start()].strip(" ,;:–—-")
    after = context[match.end():].strip(" ,;:–—-")
    if not before or not (_JOB_LEAD_RE.search(before) or _FOUNDER_RE.search(before) or _DEPT_HEAD_RE.search(before)):
        return context
    if contact_name:
        low_name = contact_name.casefold()
        if low_name not in before.casefold() or low_name in after.casefold():
            return context
    elif _reporting_contacts([context[match.start():]])[0]:
        return context
    return before


def _split_reporting_title_name(raw_title):
    """Separate a trailing person name from a captured reporting title."""
    cleaned = re.sub(r"^(?:the|our)\s+", "", raw_title, flags=re.I).strip(" ,;:–—-")
    if "," in cleaned:
        head, tail = (part.strip(" ,;:–—-") for part in cleaned.rsplit(",", 1))
        if (head and _looks_like_person_name(tail)
                and not _FUNCTION_TITLE.search(tail)
                and not _REPORTING_GEO_TAIL_RE.search(tail)):
            return head, tail
    tokens = cleaned.split()
    for size in (3, 2):
        if len(tokens) <= size:
            continue
        prev = tokens[-size - 1].lower().rstrip(",")
        if prev in {"of", "for", "in", "and", "&"}:
            continue
        head = " ".join(tokens[:-size]).strip(" ,;:–—-")
        tail = " ".join(tokens[-size:]).strip(" ,;:–—-")
        if (head and (_FUNCTION_TITLE.search(head) or _DEPT_HEAD_RE.fullmatch(head))
                and _looks_like_person_name(tail)
                and not _FUNCTION_TITLE.search(tail)
                and not _REPORTING_GEO_TAIL_RE.search(tail)):
            return head, tail
    return cleaned, None


def listing_title(context, fallback):
    cleaned = _strip_trailing_reports_clause(context or "")
    if _REPORTS_RE.search(cleaned):
        return fallback
    titles = {}
    for m in _FUNCTION_TITLE.finditer(cleaned):
        if role_category(m[0]) == "dept_head":
            titles.setdefault(m[0].casefold(), m[0])
    return next(iter(titles.values())) if len(titles) == 1 else fallback


def _reporting_contacts(lines):
    """Named supervisors can be looked up by full name. A title alone is a search hint."""
    names, titles = {}, []
    for i, line in enumerate(lines):
        match = _MANAGER_RE.search(line) or _REPORTS_RE.search(line)
        if not match or _BOILERPLATE_LINE_RE.search(line):
            continue
        detail = re.sub(r"^\s*(?:is\b)?[\s:–—/-]*", "", line[match.end():], flags=re.I)
        if not detail and i + 1 < len(lines):
            detail = lines[i + 1]
        if title := _REPORTING_TITLE_RE.match(detail):
            clean_title, trailing_name = _split_reporting_title_name(title[0])
            if clean_title:
                titles.append(clean_title)
            if trailing_name:
                names[trailing_name.casefold()] = trailing_name
        elif name := _NAME_SEQUENCE_RE.match(detail):
            if _looks_like_person_name(name[0]):
                names[name[0].casefold()] = name[0]
    return list(names.values())[:3], list(dict.fromkeys(titles))[:3]


def _name_key(name):
    folded = unicodedata.normalize("NFKD", name.casefold())
    return "".join(c for c in folded if not unicodedata.combining(c)).replace(" ", ".")


def _name_variants(name):
    """Return conservative mailbox local-part variants for an explicitly printed full name."""
    folded = unicodedata.normalize("NFKD", str(name or "").casefold())
    ascii_clean = "".join(c for c in folded if not unicodedata.combining(c))
    parts = [p for p in re.findall(r"[a-z0-9]+", ascii_clean) if p]
    if len(parts) < 2:
        return set()
    first, last = parts[0], parts[-1]
    variants = {f"{first}.{last}", f"{first}_{last}", f"{first}-{last}", f"{first}{last}"}
    if len(last) >= 3:
        variants.add(f"{first[0]}{last}")
    if len(parts) > 2:
        mid = ".".join(parts)
        variants.add(mid)
    return variants


def _mailbox_name(context, email):
    """Use a literal printed mailbox (first.last, first_last, first-last, firstlast, flast) to select a name."""
    local = email.partition("@")[0].lower()
    if len(local) < 4:
        return None
    for match in re.finditer(r"\b[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'’\-A-ZÀ-ÖØ-Þ]+\b", context):
        words = context[match.start():].split()[:4]
        for length in range(2, len(words) + 1):
            name = " ".join(words[:length]).strip(" ,:;()–—.")
            if local in _name_variants(name) and _looks_like_person_name(name):
                return name
    return None


def _contact_name(context, email):
    # Never derive a name, much less a new address, from a mailbox.
    if name := _mailbox_name(context, email):
        return name
    match = _NAME_BEFORE_EMAIL_RE.search(context)
    if match and _looks_like_person_name(match[1]):
        return match[1]
    choices = []
    for match in _NAME_SEQUENCE_RE.finditer(context):
        parts = match[0].split()
        while parts and (parts[0].lower() in _NON_NAME_WORDS or
                         _JOB_LEAD_RE.fullmatch(parts[0]) or _JD_RECRUITER_RE.fullmatch(parts[0])):
            parts.pop(0)
        name = " ".join(parts)
        if _looks_like_person_name(name):
            choices.append(name)
    if len(choices) == 1:
        return choices[0]
    local_tokens = {tok for tok in re.split(r"[._+\-]", email.partition("@")[0].lower()) if tok}
    matches = [n for n in choices if n.split()[0].lower() in local_tokens]
    return matches[0] if len(matches) == 1 else None


def _jd_lines(raw):
    """Keep visible text, inline markup and mailto evidence in the same block."""
    raw = re.sub(r"<(" + _EMAIL_RE.pattern + r")>", r" \1 ", str(raw or ""))
    links = []
    if "<" in raw and ">" in raw:
        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "noscript", "template"]):
            tag.decompose()
        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"]).strip()
            if href.lower().startswith("mailto:"):
                email = _clean_email(href)
                if email and email not in anchor.get_text().lower():
                    anchor.append(" " + email)
            elif "linkedin.com/" in href.lower():
                links.append(href)
        for block in soup.find_all([
            "p", "div", "li", "br", "tr", "section",
            "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd", "hr", "header", "footer",
        ]):
            block.insert_before("\n")
            block.insert_after("\n")
        raw = soup.get_text(" ")
    links.extend(_LINKEDIN_IN_RE.findall(raw))
    lines = [_deobfuscate_line(" ".join(line.split())) for line in raw.splitlines() if line.strip()]
    return lines, links


_PROSE_PAREN_RE = re.compile(
    r":|\b(?:note|fyi|please|if|when|who|that|which|is|are|was|were|will|be|being|been|"
    r"has|have|had|can|could|may|might|should|would|busy|away|unavailable|vacation|"
    r"leave|reviews?|prefers?|reports?)\b",
    re.I,
)
_STANDALONE_REPORTS_RE = re.compile(r"^\s*report(?:s|ing)?\s+(?:directly\s+)?to\b", re.I)


def _filter_right_context(right):
    """Drop 'reports to' clauses and prose parentheticals while keeping role labels."""
    def _paren(m):
        inner = m.group(1).strip(" .,:;–—-")
        if not inner or _REPORTS_RE.search(inner) or _BOILERPLATE_LINE_RE.search(inner):
            return ""
        if _EXCLUDED_ROLE_RE.search(inner) or _PROSE_PAREN_RE.search(inner):
            return ""
        if role_category(inner) != "other" and len(inner.split()) <= 5:
            return m.group(0)
        return ""

    # Strip any trailing unclosed parenthetical before capping length.
    cleaned = re.sub(r"\(([^)]*)\)", _paren, right)
    cleaned = re.sub(r"\([^)]*$", "", cleaned)
    rep_match = re.search(r"(?:^|[,(\s–—\-])" + _REPORTS_RE.pattern, cleaned, re.I)
    if rep_match:
        cleaned = cleaned[:rep_match.start()]
    return re.split(r"[;|]|(?<=[.!?])\s+", cleaned, maxsplit=1)[0][:65]


# Nordic job ads often put phone numbers between the role and the address.
# Only bridge lines containing a phone number alone, never a second person.
_PHONE_LINE = re.compile(r"(?:tel|telefon|phone|mob|puh|p)?[.: ]*\+?\d[\d ()–-]{5,24}\d[, ]*", re.I)
_PHONE_LABEL = re.compile(r"\b(?:tel|puh|p|mob)\.\s*(?=\+?\d)", re.I)


def _contact_block(lines, index, match):
    line = lines[index]
    left = _EMAIL_RE.split(line[:match.start()])[-1][-145:]
    right = line[match.end():]
    left = _PHONE_LABEL.sub("", left)
    left = re.split(r"[;|]|(?<=[.!?])\s+(?![Ee]mail\b)", left)[-1]
    if _EMAIL_RE.search(right):
        right = ""
    else:
        right = _filter_right_context(right)
    # Descriptions often list a name, role, dept and email on consecutive lines.
    if len(left.strip()) < 85 and "@" not in line[:match.start()]:
        for previous in reversed(lines[max(0, index - 3):index]):
            if len(previous) > 120 or "@" in previous or _BOILERPLATE_LINE_RE.search(previous):
                break
            if _PHONE_LINE.fullmatch(previous):
                continue
            if _STANDALONE_REPORTS_RE.match(previous):
                break
            if (_MANAGER_RE.search(left) or _JD_RECRUITER_RE.search(left) or _FOUNDER_RE.search(left)
                    or _JOB_LEAD_RE.search(left)):
                break
            if not (_MANAGER_RE.search(previous) or _FOUNDER_RE.search(previous)
                    or _JD_RECRUITER_RE.search(previous) or _JOB_LEAD_RE.search(previous)
                    or _looks_like_person_name(previous)):
                break
            left = previous + " " + left
    return " ".join((left + " " + right).split())


def _is_recruiter_text(text):
    cleaned = _RESTRICTED_RE.sub(" ", text or "")
    return bool(_JD_RECRUITER_RE.search(cleaned) or _HR_RE.search(cleaned) or _RECRUITER_RE.search(cleaned))


def _recruiter_linkedin_urls(raw_description, lines, recruiter_emails):
    """Return /in/ LinkedIn URLs appearing inside or right below recruiter blocks."""
    blocked = set()

    def _is_rec_block(text):
        low = (text or "").lower()
        if any(em in low for em in recruiter_emails):
            return True
        return _is_recruiter_text(text) and not (_MANAGER_RE.search(text) or _FOUNDER_RE.search(text))

    rec_lines = {i for i, line in enumerate(lines) if _is_rec_block(line)}
    for i, line in enumerate(lines):
        found = _LINKEDIN_IN_RE.findall(line)
        if not found:
            continue
        if i in rec_lines or (
            (i - 1) in rec_lines
            and "@" not in line
            and not (_MANAGER_RE.search(line) or _FOUNDER_RE.search(line))
        ):
            for url in found:
                if (li := _clean_linkedin(url)) and "/in/" in li:
                    blocked.add(li)
    raw = str(raw_description or "")
    if "<" in raw and ">" in raw:
        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "noscript", "template"]):
            tag.decompose()
        block_tags = ("p", "div", "li", "tr", "section", "dt", "dd", "header", "footer")
        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"]).strip()
            if "linkedin.com/" not in href.lower():
                continue
            li = _clean_linkedin(href)
            if not li or "/in/" not in li:
                continue
            container = anchor.find_parent(block_tags)
            block_text = container.get_text(" ", strip=True) if container else anchor.get_text(" ", strip=True)
            if _is_rec_block(block_text):
                blocked.add(li)
    return blocked


def extract_jd_contacts(raw_description, comp_domain=""):
    """Extract individually attributed contacts and preserve the raw JD audit fields."""
    lines, links = _jd_lines(raw_description)
    manager_names, reporting_titles = _reporting_contacts(lines)
    linkedin = list(dict.fromkeys(
        li for url in links if (li := _clean_linkedin(url)) and "/in/" in li
    ))[:10]
    clue = None
    contacts = {}
    recruiter_emails = set()
    for index, line in enumerate(lines):
        if (not clue and _HIRING_CLUE_RE.search(line) and not _BOILERPLATE_LINE_RE.search(line)
                and not _JD_RECRUITER_RE.search(line) and not _HR_RE.search(line)
                and not _RECRUITER_RE.search(line)):
            clue = line[:400]
        group = re.match(r"^(?:our )?((?:co[- ]?)?founders|hiring managers)\s*:", line, re.I)
        for match in _EMAIL_RE.finditer(line):
            email = _clean_email(match[0])
            if not email or is_boilerplate_email(email):
                continue
            host = email.partition("@")[2]
            if host in _FREEMAIL_DOMAINS or not _matches_company_email_domain(host, comp_domain):
                continue
            context = _contact_block(lines, index, match)
            if group and not re.search(r"[.!?]\s", line[:match.start()]):
                # Carry an explicit plural heading only across a list of named people.
                detail = context.removeprefix(group[0]).strip(" ,;()")
                detail = re.sub(r"^(?:and|&)\s+", "", detail, flags=re.I)
                if _looks_like_person_name(detail):
                    context = f"{group[1][:-1]}: {detail}"
            if _BOILERPLATE_LINE_RE.search(context) or _EXCLUDED_ROLE_RE.search(context):
                continue
            contact_name = _contact_name(context, email)
            role_context = _RESTRICTED_RE.sub(" ", context)
            stripped_context = _strip_trailing_reports_clause(role_context, contact_name=contact_name)
            if is_generic_email(email):
                title, rank = "Company inbox", 0
            elif _is_recruiter_text(role_context):
                recruiter_emails.add(email)
                title, rank = "Recruiter", 1
            elif _MANAGER_RE.search(role_context):
                title, rank = "Hiring Manager", 5
            elif _FOUNDER_RE.search(role_context):
                title, rank = "Founder", 4
            elif _REPORTS_RE.search(stripped_context):
                supervisors, _ = _reporting_contacts([context])
                if contact_name and contact_name in supervisors:
                    title, rank = "Reporting Manager", 5
                else:
                    title, rank = "Job contact", 2
            elif lead := _JOB_LEAD_RE.search(stripped_context):
                label = listing_title(stripped_context, lead[0])
                title, rank = f"{label} (job listing)", 3
            else:
                title, rank = "Job contact", 2
            if rank == 1:
                if contacts.get(email, (-1,))[0] == 4:
                    recruiter_emails.discard(email)
                    continue
                contacts[email] = (rank, {
                    "name": contact_name,
                    "email": email, "title": title, "provider": "jd_direct",
                    "source_kind": "jd", "evidence": context[:360],
                })
            elif email not in recruiter_emails and rank > contacts.get(email, (-1,))[0]:
                contacts[email] = (rank, {
                    "name": contact_name if rank else None,
                    "email": email, "title": title, "provider": "jd_direct",
                    "source_kind": "jd", "evidence": context[:360],
                })

    people = [person for _, person in sorted(contacts.values(), key=lambda pair: -pair[0])]
    restricted = any(_RESTRICTED_RE.search(line) for line in lines)
    if not (people or linkedin or clue or manager_names or reporting_titles or restricted):
        return None
    # Retain negative evidence internally so the same mailbox cannot re-enter
    # through the company cache. Never export it as the listing's contact.
    visible = [person for person in people if person["email"] not in recruiter_emails]
    first = visible[0] if visible else {}
    if recruiter_emails and linkedin:
        rec_linkedin = _recruiter_linkedin_urls(raw_description, lines, recruiter_emails)
        linkedin = [li for li in linkedin if li not in rec_linkedin]
    return {
        "contact_name": first.get("name"),
        "contact_email": first.get("email"),
        "contact_linkedin_url": linkedin[0] if linkedin else None,
        "hiring_clue": clue,
        "emails": [c["email"] for c in visible],
        "linkedin_urls": linkedin,
        "candidates": people,
        "manager_names": manager_names,
        "reporting_titles": reporting_titles,
        "restricted": restricted,
    }


def classify_size(employee_count):
    """Return (size_bucket, target_role, is_fuzzy)."""
    if isinstance(employee_count, bool) or (isinstance(employee_count, float) and not employee_count.is_integer()):
        return "unknown", "unknown", False
    try:
        n = int(employee_count)
    except (TypeError, ValueError, OverflowError):
        return "unknown", "unknown", False
    if not 0 < n <= 5_000_000:
        return "unknown", "unknown", False
    is_fuzzy = FUZZY_MIN_EMPLOYEES <= n <= FUZZY_MAX_EMPLOYEES
    if n < 30:
        return "startup_lt30", "founder", is_fuzzy
    if n <= 300:
        return "mid_30_300", "hiring_manager", is_fuzzy
    return "enterprise_gt300", "hiring_manager", False


def company_size(company):
    """Route using the whole supported interval, keeping the exact count nullable."""
    if company.get("employee_count") not in (None, ""):
        return classify_size(company["employee_count"])
    if company.get("manual_override") or company.get("headcount_source") not in {"listing_range", "site_range", "reported_range"}:
        return classify_size(None)
    bounds = company.get("discovery") or company
    lo, hi = bounds.get("employee_min"), bounds.get("employee_max")
    if classify_size(lo)[1] == "unknown" or classify_size(hi)[1] == "unknown":
        return classify_size(None)
    lo, hi = int(lo), int(hi)
    if lo > hi or lo < 30 <= hi:
        return classify_size(None)
    bucket, role, _ = classify_size(lo)
    if classify_size(hi)[0] != bucket:
        bucket = "enterprise_gt300" if lo >= 300 and hi > 300 else "unknown"
    return (bucket, role, lo <= 45 and hi >= 20)


def role_category(title):
    t = title or ""
    if _EXCLUDED_ROLE_RE.search(t) or re.search(
        r"\b(?:assistant to|office of|chief of staff to|founder['’]s office|founder in residence)\b", t, re.I
    ):
        return "other"
    if _RECRUITER_RE.search(t):
        return "recruiter"
    if _HR_RE.search(t):
        return "hr"
    if _FOUNDER_RE.search(t):
        return "founder"
    if _MANAGER_RE.search(t) or re.search(r"\breporting manager\b", t, re.I):
        return "hiring_manager"
    if _DEPT_HEAD_RE.search(t):
        return "dept_head"
    if _EXEC_RE.search(t):
        return "exec"
    return "other"


# Prefer specific functions over generic words like "engineer" or "manager".
_JOB_FUNCTIONS = (
    ("Marketing", r"marketing|growth marketer|communications|public relations|seo|content writer|marknadschef"),
    ("Sales", r"sales|account executive|account manager|business development|partnerships|commercial|försäljningschef|vertrieb"),
    ("Customer Success", r"customer success|customer support|customer service"),
    ("Finance", r"finance|financial|accounting|accountant|controller|treasury|fp&a|ekonomichef"),
    ("Product", r"product (?:manager|owner|lead|management)|produktchef"),
    ("EHS", r"ehs|hse|hseq|occupational safety|health (?:and|&) safety"),
    ("Construction", r"construction|site manager|byggprojekt"),
    ("Project Management", r"project manag\w+|program manag\w+|projektledare|projektleiter"),
    ("Civil Engineering", r"civil|structural|geotechnical|byggnadskonstruktör|konstruktör"),
    ("Electrical Engineering", r"electrical|ec&i|power systems|substation|elektrotechnik"),
    ("Mechanical Engineering", r"mechanical|piping|stress engineer|maschinenbau"),
    ("Manufacturing", r"manufacturing|production|plant manager|maintenance|driftschef|produktion"),
    ("Quality", r"quality (?:assurance|control|manager|engineer)|qa/qc|qualität"),
    ("Design", r"ux|ui|graphic designer|product designer|user experience"),
    ("Data", r"data (?:analyst|scien\w+|engineer\w*|architect)|analytics|machine learning"),
    ("IT", r"cybersecurity|information security|it (?:support|systems|administrator|manager)|it-chef"),
    ("Engineering", r"software|frontend|backend|front[ -]end|back[ -]end|full[ -]stack|devops|developer|sre|platform engineer|engineering manager|entwicklung"),
    ("Supply Chain", r"supply chain|procurement|logistics|einkauf"),
    ("Sustainability", r"sustainability|sustainable|esg|carbon accounting|climate|decarboniz\w*|net zero|lca|life[ -]?cycle|biodiversity|environmental|renewable|battery|hydrogen|energy transition|hållbarhet|miljö|energi|nachhaltigkeit|umwelt"),
    ("Policy", r"policy|public affairs|regulatory|advocacy"),
    ("Strategy", r"strategy|corporate development|chief of staff"),
    ("R&D", r"r&d|research and development|research scientist"),
    ("Legal", r"legal|counsel|lawyer"),
    ("Operations", r"operations|operational"),
)


def job_department(job):
    title = job.get("title") or ""
    if _HR_RE.search(title) or _RECRUITER_RE.search(title):
        return "HR"
    for department, pattern in _JOB_FUNCTIONS:
        if re.search(r"\b(?:" + pattern + r")\b", title, re.I):
            return department
    return job.get("department")


_FUNCTION_ALIASES = {
    "structural": "civil", "geotechnical": "civil", "byggnadskonstruktör": "civil", "konstruktör": "civil",
    "construction": "civil", "site manager": "construction",
    "projektledare": "project", "projektleiter": "project",
    "piping": "mechanical", "stress engineer": "mechanical", "maschinenbau": "mechanical",
    "ec&i": "electrical", "power systems": "electrical", "substation": "electrical", "elektrotechnik": "electrical",
    "hseq": "ehs", "hse": "ehs", "occupational safety": "ehs", "health and safety": "ehs",
    "health & safety": "ehs", "safety": "ehs",
    "esg": "sustainability", "carbon accounting": "sustainability", "sustainable": "sustainability",
    "climate": "sustainability", "decarbonization": "sustainability", "net zero": "sustainability",
    "environmental": "sustainability", "environment": "sustainability", "biodiversity": "sustainability",
    "lca": "sustainability", "renewable": "sustainability", "energy transition": "sustainability",
    "hållbarhet": "sustainability", "miljö": "sustainability", "nachhaltigkeit": "sustainability", "umwelt": "sustainability",
    "cso": "sustainability",
    "procurement": "supply", "logistics": "supply", "supply chain": "supply", "einkauf": "supply",
    "software": "engineering", "frontend": "engineering", "backend": "engineering",
    "front-end": "engineering", "back-end": "engineering", "full-stack": "engineering",
    "devops": "engineering", "developer": "engineering", "sre": "engineering",
    "platform engineer": "engineering", "cto": "engineering", "entwicklung": "engineering",
    "analytics": "data", "machine learning": "data",
    "accounting": "finance", "accountant": "finance", "financial": "finance",
    "controller": "finance", "treasury": "finance", "fp&a": "finance", "cfo": "finance", "ekonomichef": "finance",
    "coo": "operations", "operational": "operations", "driftschef": "manufacturing", "produktion": "manufacturing",
    "qualität": "quality",
    "cmo": "marketing", "marknadschef": "marketing",
    "communications": "marketing", "public relations": "marketing", "seo": "marketing",
    "content writer": "marketing", "growth marketer": "marketing",
    "business development": "sales", "account executive": "sales", "account manager": "sales",
    "partnerships": "sales", "commercial": "sales", "cro": "sales", "försäljningschef": "sales", "vertrieb": "sales",
    "cpo": "product", "produktchef": "product",
    "ux": "design", "ui": "design", "graphic designer": "design", "product designer": "design",
    "user experience": "design",
    "human resources": "hr", "chro": "hr",
    "information technology": "it", "cybersecurity": "it", "information security": "it",
    "cio": "it", "ciso": "it", "it-chef": "it",
    "counsel": "legal", "lawyer": "legal", "clo": "legal",
    "r&d": "research", "research and development": "research",
}
_WEAK_TERMS = {
    "and", "for", "the", "of", "in", "to", "solutions", "services", "management",
    "technical", "support", "business", "development", "executive", "leadership", "global",
    "head", "director", "manager", "vp", "lead", "senior", "regional", "country", "group",
    "chief", "officer", "team",
}
_DISCIPLINE_TERMS = frozenset({"civil", "mechanical", "electrical"})


def _function_terms(value):
    text = (value or "").lower()
    tokens = set(re.findall(r"[a-z]{2,}", text))
    for phrase, alias in _FUNCTION_ALIASES.items():
        if phrase in tokens or (not phrase.isascii() or not phrase.isalpha()) and phrase in text:
            tokens.add(alias)
    return tokens - _WEAK_TERMS


def _clause_terms(value):
    terms = _function_terms(value)
    if terms & _DISCIPLINE_TERMS:
        terms.discard("engineering")
    if terms & {"sales", "data", "marketing"}:
        terms.discard("engineering")
    if "marketing" in terms:
        terms.discard("product")
    return terms


def _employee_bounds(company):
    if not isinstance(company, dict):
        return None
    raw = company.get("employee_count")
    if raw not in (None, ""):
        if classify_size(raw)[1] == "unknown":
            return None
        n = int(raw)
        return n, n
    if company.get("manual_override") or company.get("headcount_source") not in {
        "listing_range", "site_range", "reported_range",
    }:
        return None
    disc = company.get("discovery") if isinstance(company.get("discovery"), dict) else {}
    lo = company.get("employee_min") if company.get("employee_min") not in (None, "") else disc.get("employee_min")
    hi = company.get("employee_max") if company.get("employee_max") not in (None, "") else disc.get("employee_max")
    if classify_size(lo)[1] == "unknown" or classify_size(hi)[1] == "unknown":
        return None
    lo, hi = int(lo), int(hi)
    return (lo, hi) if lo <= hi else None


def _is_small_company_30_100(company):
    bounds = _employee_bounds(company)
    return bool(bounds and 30 <= bounds[0] and bounds[1] <= 100)


def department_match(title, departments, *, company=None):
    if role_category(title) != "dept_head":
        return False
    if _IC_MANAGER_RE.match(str(title or "").strip()):
        return False
    clauses = re.split(r"\s+(?:&|and|/)\s+|,\s*", title or "", flags=re.I)
    if len(clauses) > 1:
        terms = set()
        for clause in clauses:
            terms |= _clause_terms(clause)
        if re.search(r"\bhealth\s+(?:&|and)\s+safety\b", title or "", re.I):
            terms.add("ehs")
    else:
        terms = _clause_terms(title)
    small_tech = _is_small_company_30_100(company) and (
        "cto" in terms or (
            "engineering" in terms and not (terms & (_DISCIPLINE_TERMS | {"sales", "data", "marketing"}))
        )
    )
    for dept in departments:
        wanted = _function_terms(dept)
        if wanted & _DISCIPLINE_TERMS:
            if small_tech:
                return True
            wanted.discard("engineering")
        if terms & wanted:
            return True
    return False


def small_company_founder(title, company):
    return role_category(title) == "founder" and _is_small_company_30_100(company)


def matches_target(title, role, departments=()):
    category = role_category(title)
    if role == "founder":
        return category == "founder"
    if role in {"hiring_manager", "hiring_manager_or_ta"}:
        return category == "hiring_manager" or department_match(title, departments)
    return False


def search_titles(role, departments=(), reporting_titles=()):
    """Use reporting lines verbatim and turn board departments into manager titles."""
    if role == "founder":
        return ["Founder", "Co-Founder", "Founding Partner"]
    titles = [*reporting_titles, "Hiring Manager"]
    for department in departments:
        # The board uses names like "Engineering & Technical Solutions".
        for team in re.split(r"\s+(?:&|/)\s+|,\s*", department):
            team = team.split("(")[0].strip()
            if not team or len(team) > 45 or not _function_terms(team):
                continue
            titles.extend([f"Head of {team}", f"{team} Manager", f"Director of {team}"])
    return list(dict.fromkeys(titles))[:45]


def provider_rank(person, departments, reporting_titles):
    title = person.get("title") or person.get("position") or ""
    exact = title.casefold() in {t.casefold() for t in reporting_titles}
    index = next((i for i, d in enumerate(departments) if department_match(title, [d])), len(departments))
    return (not exact, index, not person.get("has_email", True))


def _candidate_score(cand, target_role, departments=()):
    """Role relevance is a hard gate. Verification breaks ties within a role."""
    title = cand.get("title")
    status = cand.get("email_status")
    direct = bool(cand.get("email") and not is_generic_email(cand["email"]))
    return (
        matches_target(title, target_role, departments),
        direct and status in {"verified", "valid", "mx_valid"},
        direct, status in {"verified", "valid"},
        role_category(title) == "hiring_manager",
        bool(cand.get("linkedin_url")), bool(cand.get("name")),
    )


def work_email(raw, domain, *, allow_inbox=False):
    email = _clean_email(raw)
    if not email or is_boilerplate_email(email) or (not allow_inbox and is_generic_email(email)):
        return None
    host = email.partition("@")[2]
    if host in _FREEMAIL_DOMAINS or not _matches_company_email_domain(host, domain):
        return None
    return email


def candidate_status(candidate, domain, mx_valid):
    email = candidate.get("email")
    # An MX result is specific to the exact mail domain queried.
    if email and domain and email.partition("@")[2] != domain:
        mx_valid = None
    status = normalize_email_status(candidate.get("email_status"), email, mx_valid)
    if candidate.get("provider") in {
        "site_name_match", "web_search", "web_press_release", "github_public", "llm_jd", "llm_site",
    } and status == "mx_valid":
        return "unverified"
    return status


def normalize_email_status(raw_status, email, mx_valid):
    if not email:
        return "unknown"
    s = (raw_status or "").strip().lower()
    if s in {"invalid", "bounced", "undeliverable"} or mx_valid is False:
        return "invalid"
    if s in {"verified", "valid"}:
        return "verified"
    if s in {"accept_all", "accept-all", "catch_all", "catch-all", "risky", "disposable"}:
        return "unverified"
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


def link_listing_contacts(openings):
    """Share identity evidence only. The hiring relationship must come from this job."""
    blocked = set()
    identities = defaultdict(dict)
    restricted = set()
    for _, jd in openings:
        blocked.update(jd.get("blocked_emails") or ())
        for person in jd.get("candidates", []):
            email = person["email"]
            name = person.get("name")
            if jd.get("restricted"):
                restricted.add(email)
            if role_category(person["title"]) in {"recruiter", "hr"}:
                blocked.add(email)
            elif name and work_email(email, jd["domain"]) and _mailbox_name(name, email):
                identities[name.casefold()][email] = person
    for _, jd in openings:
        jd["blocked_emails"] = blocked
        for name in jd.get("manager_names", []):
            matches = identities.get(name.casefold(), {})
            if len(matches) != 1:
                continue
            email, person = next(iter(matches.items()))
            if email not in blocked and email not in restricted and email not in jd.get("emails", []):
                jd.setdefault("candidates", []).append({
                    **person, "title": "Reporting Manager", "provider": "jd_named_manager",
                })


def founders_by_domain(jd_rows):
    """Only a founder attribution can legitimately span jobs at the same company."""
    out = defaultdict(list)
    for row in jd_rows:
        if row.get("domain") and not row.get("restricted"):
            for cand in row.get("candidates", []):
                if (role_category(cand.get("title")) == "founder"
                        and cand["email"] not in row.get("blocked_emails", ())):
                    out[row["domain"]].append({**cand, "provider": "jd_founder"})
    return out


def published_name_matches(domain, people, emails, manager_names, *, allow_founder_first_name=False):
    """Join an explicit role to an independently published first.last (or unique founder first) mailbox."""
    by_local = defaultdict(set)
    for raw in emails:
        if email := work_email(raw, domain):
            by_local[email.partition("@")[0]].add(email)
    known = {p.get("email") for p in people if p.get("email")}
    named = {p["name"].casefold() for p in people if p.get("name")}
    supervisors = [
        {"name": name, "title": "Named supervisor (listing)"}
        for name in manager_names if name.casefold() not in named
    ]
    all_people = [*people, *supervisors]
    first_name_counts = defaultdict(int)
    if allow_founder_first_name:
        seen_names = set()
        for person in all_people:
            nm = (person.get("name") or "").strip()
            if nm and nm.casefold() not in seen_names and _looks_like_person_name(nm):
                seen_names.add(nm.casefold())
                first_name_counts[nm.split()[0].casefold()] += 1
    for person in all_people:
        name = person.get("name")
        if not name or person.get("email") or not _looks_like_person_name(name):
            continue
        if role_category(person.get("title")) in {"hr", "recruiter"}:
            continue
        matches = by_local.get(_name_key(name), set())
        if len(matches) != 1:
            for variant in _name_variants(name):
                cand_matches = by_local.get(variant, set())
                if len(cand_matches) == 1:
                    matches = cand_matches
                    break
        if len(matches) != 1 and allow_founder_first_name and role_category(person.get("title")) == "founder":
            first_key = _name_key(name.split()[0])
            if len(first_key) >= 4 and "." not in first_key and first_name_counts.get(name.split()[0].casefold()) == 1:
                matches = by_local.get(first_key, set())
        if len(matches) != 1:
            continue
        email = next(iter(matches))
        if email not in known:
            yield {**person, "email": email, "email_status": "unverified", "provider": "site_name_match"}


def _status_for_host(person, email, domain, mx_valid, mx_hosts):
    dom = (domain or "").strip().lower()
    email_host = email.partition("@")[2] if email else ""
    if email_host and email_host != dom and isinstance(mx_hosts, dict) and isinstance(mx_hosts.get(email_host), bool):
        return candidate_status({**person, "email": email}, email_host, mx_hosts[email_host])
    return candidate_status({**person, "email": email}, dom, mx_valid)


def select_company_contact(
    size_bucket, target_role, is_fuzzy, candidates, site_info=None,
    mx_valid=None, mail_provider=None, domain=None, mx_hosts=None,
):
    """Cache complete people. A department-level lead still needs job-level evidence."""
    site_info = site_info or {}
    departments = site_info.get("departments") or ()
    people = [*candidates, *(site_info.get("people") or [])]
    # Do not associate standalone addresses with the nearest name on the site.
    for raw in site_info.get("emails") or ():
        if is_generic_email(raw):
            people.append({"email": raw, "title": "Company inbox", "provider": "site_crawl"})

    invalid = {
        clean for person in people
        if (clean := _clean_email(person.get("email")))
        and (_status_for_host(person, clean, domain, mx_valid, mx_hosts) == "invalid"
             or role_category(person.get("title")) in {"hr", "recruiter"})
    }
    from outreach_exports import safe_http_url

    usable = []
    for person in people:
        email = work_email(person.get("email"), domain, allow_inbox=True)
        if email in invalid:
            email = None
        linkedin = _clean_linkedin(person.get("linkedin_url"))
        name = person.get("name")
        title = person.get("title")
        if role_category(title) in {"hr", "recruiter"}:
            continue
        if not (name or linkedin or email) or _EXCLUDED_ROLE_RE.search(title or ""):
            continue
        item = {
            "name": name, "title": title, "email": email,
            "email_status": _status_for_host(person, email, domain, mx_valid, mx_hosts),
            "linkedin_url": linkedin if "/in/" in linkedin else None,
            "provider": person.get("provider") or "site_crawl",
        }
        src_url = safe_http_url(person.get("source_url"))
        if src_url:
            item["source_url"] = src_url
        evidence = str(person.get("evidence") or "").strip()
        if evidence:
            item["evidence"] = evidence[:200]
        usable.append(item)

    usable.sort(key=lambda c: _candidate_score(c, target_role, departments), reverse=True)
    primary = {}
    alts = []
    seen = set()
    for person in usable:
        key = person["email"] or person["linkedin_url"] or (person["name"], person["title"])
        if key in seen:
            continue
        seen.add(key)
        if (not primary and matches_target(person["title"], target_role, departments)
                and (not person["email"] or not is_generic_email(person["email"]))):
            primary = person
        else:
            alts.append(person)

    notes = []
    if mail_provider:
        notes.append(f"mx:{mail_provider}")
    if site_info.get("wikidata_qid"):
        notes.append(f"wikidata:{site_info['wikidata_qid']}")
    if is_fuzzy:
        other = next((p for p in alts if not matches_target(p["title"], target_role, departments)), None)
        if other:
            alts.remove(other)
            alts.insert(0, other)
        notes.append("Fuzzy headcount (20-45).")
    if size_bucket == "unknown":
        notes.append("headcount_unknown")
    if not primary:
        notes.append("No matching contact found.")
        if site_info.get("spa_likely"):
            notes.append("site_spa")
    elif not primary["email"] and primary["linkedin_url"]:
        notes.append("linkedin_only")
    email_type = _email_type(primary.get("email"), primary.get("title"))
    status = primary.get("email_status", "unknown")
    confidence = _compute_confidence(email_type, status, primary.get("linkedin_url"))
    if primary and target_role != "founder":
        notes.append("Review the hiring manager for each opening.")
        if confidence != "none":
            confidence = "low"
    return {
        "primary_name": primary.get("name"), "primary_title": primary.get("title"),
        "primary_email": primary.get("email"), "primary_email_type": email_type,
        "primary_email_verified": status, "primary_linkedin_url": primary.get("linkedin_url"),
        "company_linkedin_url": _clean_linkedin(site_info.get("company_linkedin_url")) or None,
        "alt_contacts": alts, "source_provider": primary.get("provider"),
        "confidence": confidence, "notes": " ".join(notes) or None,
    }


def company_candidates(company):
    """Recover whole identities from the domain cache. Ignore legacy JD rollups."""
    primary = {
        "name": company.get("primary_name"), "title": company.get("primary_title"),
        "email": company.get("primary_email"), "email_status": company.get("primary_email_verified"),
        "linkedin_url": company.get("primary_linkedin_url"), "provider": company.get("source_provider"),
    }
    if company.get("manual_override"):
        return [{**primary, "provider": "manual"}]
    return [
        person for person in [primary, *(company.get("alt_contacts") or [])]
        if isinstance(person, dict) and person.get("provider") not in {
            "jd_consensus", "jd_direct", "jd_founder", "jd_named_manager", "llm_jd",
        }
        and (person.get("title") or person.get("email"))
    ]


def select_job_contact(job, jd, company):
    """Resolve one opening. Company-level JD consensus never proves ownership."""
    company = company or {}
    domain = jd.get("domain")
    size_bucket, role, _ = company_size(company)
    outcome = {
        "size_bucket": size_bucket, "target_role": role,
        "primary_name": None, "primary_title": None, "primary_email": None,
        "primary_linkedin_url": None, "primary_email_type": "none",
        "primary_email_verified": "unknown", "source_provider": None,
        "confidence": "none", "match_status": "missing_contact",
        "match_evidence": None, "review_email": None,
        "restricted": bool(jd.get("restricted")),
    }
    if not domain:
        outcome["match_status"] = "missing_domain"
        return outcome

    domain_norm = domain.strip().lower()
    discovery = company.get("discovery") if isinstance(company.get("discovery"), dict) else {}
    mx_hosts = discovery.get("mx_hosts") if isinstance(discovery.get("mx_hosts"), dict) else {}
    checks = discovery.get("checks") if isinstance(discovery.get("checks"), dict) else {}
    email_sources = discovery.get("email_sources") if isinstance(discovery.get("email_sources"), dict) else {}
    people = list(jd.get("candidates", ())) + company_candidates(company)
    provider_verdicts = {}
    for cand in people:
        if cand.get("provider") not in {"apollo", "hunter", "snov", "getprospect"}:
            continue
        em = work_email(cand.get("email"), domain_norm)
        if not em:
            continue
        s = (checks.get(em) or cand.get("email_status") or "").strip().lower()
        if s in {"invalid", "bounced", "undeliverable"}:
            provider_verdicts[em] = "invalid"
        elif s in {"verified", "valid"} and provider_verdicts.get(em) != "invalid":
            provider_verdicts[em] = "verified"
    if role == "unknown":
        outcome["match_status"] = "missing_headcount"
        # Preserve an explicit JD-named hiring manager/founder for review without fabricating headcount.
        for person in jd.get("candidates", ()):
            title = person.get("title") or ""
            source = person.get("provider")
            if source not in {"jd_direct", "llm_jd"} or role_category(title) not in {"hiring_manager", "founder"}:
                continue
            email = work_email(person.get("email"), domain_norm)
            if not email or email in jd.get("blocked_emails", ()) or jd.get("restricted"):
                continue
            verdict = checks.get(email) or provider_verdicts.get(email)
            own_status = (person.get("email_status") or "").strip().lower()
            p_eff = {**person, "email_status": verdict} if verdict and (verdict == "invalid" or own_status not in {"invalid", "bounced", "undeliverable"}) else person
            status = _status_for_host(p_eff, email, domain_norm, company.get("mx_valid"), mx_hosts)
            if status == "invalid":
                continue
            outcome.update(
                primary_name=person.get("name"), primary_title=title,
                review_email=email, primary_linkedin_url=_clean_linkedin(person.get("linkedin_url")) or None,
                primary_email_verified=status, source_provider=source,
                match_evidence=person.get("evidence") or title,
                confidence="low",
            )
            break
        return outcome
    manager_names = {name.casefold() for name in jd.get("manager_names", ())}
    department = job_department(job)
    hr_opening = (
        str(department or "").casefold() in {"hr", "human resources", "recruiting", "talent acquisition", "people"}
        or bool(_HR_RE.search(job.get("title") or "") or _RECRUITER_RE.search(job.get("title") or ""))
    )
    blocked = {
        _clean_email(c.get("email")) for c in people
        if (role_category(c.get("title")) in {"hr", "recruiter"} and not (hr_opening and _HR_LEADER_RE.search(c.get("title") or "")))
        or _EXCLUDED_ROLE_RE.search(c.get("title") or "")
    }
    choices = []
    for person in people:
        title = person.get("title") or ""
        source = person.get("provider")
        if role == "founder":
            if role_category(title) != "founder":
                continue
            kind = "matched"
        elif source == "manual" and role_category(title) not in {"hr", "recruiter"} and not _EXCLUDED_ROLE_RE.search(title):
            kind = "matched"
        elif source in {"jd_direct", "llm_jd"} and role_category(title) == "hiring_manager":
            kind = "matched"
        elif ((person.get("name") or "").casefold() in manager_names
              and (role_category(title) not in {"hr", "recruiter"} or (hr_opening and _HR_LEADER_RE.search(title)))):
            kind = "matched"
            evidence = f"Hiring manager named in listing: {person['name']}"
            if source == "jd_named_manager":
                evidence += ". Work address published in another live listing."
            person = {**person, "evidence": evidence}
        elif source == "jd_direct" and title.endswith(" (job listing)"):
            kind = "job_lead"
        elif (department_match(title, [department], company=company)
              or small_company_founder(title, company)
              or (hr_opening and _HR_LEADER_RE.search(title))):
            kind = "department_lead"
        else:
            continue
        email = work_email(person.get("email"), domain_norm)
        if not email or email in blocked or email in jd.get("blocked_emails", ()):
            continue
        verdict = checks.get(email)
        pv = provider_verdicts.get(email)
        own_status = (person.get("email_status") or "").strip().lower()
        if verdict:
            person = {**person, "email_status": verdict}
        elif pv == "invalid" or (pv == "verified" and own_status not in {"invalid", "bounced", "undeliverable"}):
            person = {**person, "email_status": pv}
        status = _status_for_host(person, email, domain_norm, company.get("mx_valid"), mx_hosts)
        if status == "invalid":
            continue
        if source == "site_name_match" and status != "verified":
            status = "unverified"
            person = {**person, "evidence": f"{title}. Full name matches a published work address. Check identity."}
        if status == "unverified" and kind == "matched":
            kind = "verify_email"
        priority = {"matched": 4, "verify_email": 3, "job_lead": 2, "department_lead": 1}[kind]
        rank = (priority, status == "verified", status == "mx_valid", bool(person.get("name")))
        choices.append((rank, person, email, status, kind))
    contacts = []
    seen = set()
    for _, person, email, status, kind in sorted(choices, key=lambda x: x[0], reverse=True):
        if email in seen:
            continue
        seen.add(email)
        contact = outcome.copy()
        matched = kind == "matched"
        provider = person.get("provider")
        if not matched:
            email_type = "none"
        elif role == "founder":
            email_type = "founder_or_exec"
        elif provider in {"jd_direct", "jd_named_manager", "llm_jd"}:
            email_type = "hiring_manager_jd"
        else:
            email_type = "direct_named"
        contact.update(
            primary_name=person.get("name"), primary_title=person["title"],
            primary_email=email if matched else None, review_email=None if matched else email,
            primary_linkedin_url=_clean_linkedin(person.get("linkedin_url")) or None,
            primary_email_type=email_type,
            primary_email_verified=status, source_provider=provider,
            match_status=kind, match_evidence=person.get("evidence") or person["title"],
            confidence=_compute_confidence("direct_named", status, None) if matched else "low",
        )
        if provider and (
            provider in {
                "site_crawl", "jsonld", "site_name_match",
                "llm_site", "llm_jd", "github_public", "web_search", "web_press_release",
            }
            or provider.startswith("spa_")
        ):
            page = email_sources.get(email) or person.get("source_url")
            if page and page not in str(contact["match_evidence"] or ""):
                contact["match_evidence"] = f"{contact['match_evidence']} · {page}"
        contacts.append(contact)
    if contacts:
        outcome = contacts[0]
        outcome["additional_contacts"] = contacts[1:]
    return outcome
