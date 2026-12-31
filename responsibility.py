"""Listing-specific responsibility evidence. Search terms never count as evidence."""
import re
from collections import Counter, defaultdict
from itertools import zip_longest

from contact_matching import (
    _EXCLUDED_ROLE_RE, _looks_like_person_name, _name_key, department_match,
    job_department, role_category, small_company_founder, work_email,
)
from outreach_exports import safe_http_url, _is_truthy

_NORDIC = {"sweden", "norway", "denmark", "finland", "iceland"}
_DACH = {"germany", "austria", "switzerland"}
_EUROPE = _NORDIC | _DACH | {
    "france", "netherlands", "poland", "spain", "italy", "belgium", "ireland",
    "united kingdom", "portugal", "czechia", "estonia", "latvia", "lithuania",
    "hungary", "romania", "greece", "luxembourg",
}
_EMEA = _EUROPE | {
    "united arab emirates", "saudi arabia", "south africa", "israel", "egypt",
    "qatar", "nigeria", "kenya", "turkey",
}
_COUNTRIES = _EMEA | {
    "united states", "canada", "india", "australia", "new zealand", "singapore",
    "japan", "china", "south korea", "brazil", "mexico", "argentina", "chile",
    "colombia", "malaysia", "indonesia", "philippines", "vietnam", "thailand", "taiwan",
}
_MACRO_REGIONS = {
    "nordic": _NORDIC, "nordics": _NORDIC,
    "dach": _DACH,
    "europe": _EUROPE, "eu": _EUROPE,
    "emea": _EMEA,
}
_SAFE_TITLE_ALIASES = {
    "uk": "united kingdom", "gb": "united kingdom", "great britain": "united kingdom",
    "britain": "united kingdom", "england": "united kingdom", "scotland": "united kingdom",
    "usa": "united states", "u s a": "united states", "united states of america": "united states",
    "sverige": "sweden", "norge": "norway", "danmark": "denmark", "suomi": "finland",
    "deutschland": "germany", "oesterreich": "austria", "österreich": "austria",
    "schweiz": "switzerland", "suisse": "switzerland", "holland": "netherlands",
    "the netherlands": "netherlands", "czech republic": "czechia", "uae": "united arab emirates",
}
_LOCATION_ISO_ALIASES = {
    **_SAFE_TITLE_ALIASES,
    "us": "united states", "u s": "united states",
    "se": "sweden", "no": "norway", "dk": "denmark", "fi": "finland", "is": "iceland",
    "de": "germany", "at": "austria", "ch": "switzerland", "fr": "france", "nl": "netherlands",
    "be": "belgium", "ie": "ireland", "pl": "poland", "es": "spain", "it": "italy",
    "pt": "portugal", "cz": "czechia", "in": "india", "ca": "canada", "au": "australia",
    "nz": "new zealand", "sg": "singapore", "jp": "japan", "cn": "china", "kr": "south korea",
    "br": "brazil", "mx": "mexico", "ae": "united arab emirates", "za": "south africa",
    "il": "israel", "sa": "saudi arabia",
}
_TITLE_ISO_CODES = {
    code.upper(): country for code, country in _LOCATION_ISO_ALIASES.items()
    if len(code) == 2 and code.isalpha() and code != "it"
}
_WORK_MODE_SUFFIX_RE = re.compile(
    r"\s*(?:[-–—]\s*(?:hybrid|remote|onsite|on[- ]site)|\((?:hybrid|remote|onsite|on[- ]site)\))\s*$",
    re.I,
)


def _words(value):
    return " ".join(re.findall(r"[^\W_]+", str(value or "").casefold()))


def _contains(text, phrase):
    return bool(phrase) and f" {phrase} " in f" {text} "


def _extract_title_regions(raw_title, text):
    regions = {c for c in _COUNTRIES if _contains(text, c)}
    for alias, country in _SAFE_TITLE_ALIASES.items():
        if _contains(text, alias):
            regions.add(country)
    for label, members in _MACRO_REGIONS.items():
        if _contains(text, label):
            regions |= members
    for seg in re.split(r"[,;/|()]", str(raw_title or "")):
        token = seg.strip()
        if token in _TITLE_ISO_CODES:
            regions.add(_TITLE_ISO_CODES[token])
    return regions


def scope_match(title, location):
    """Return None on explicit country conflict. Never infer location from a query."""
    text = _words(title)
    places = set()
    place_regions = set()
    for raw_part in re.split(r"[,;/|]", str(location or "")):
        cleaned = _WORK_MODE_SUFFIX_RE.sub("", raw_part)
        w = _words(cleaned)
        if not w or w in {"remote", "hybrid", "onsite", "on site", "global", "worldwide"}:
            continue
        if w in _MACRO_REGIONS:
            place_regions |= _MACRO_REGIONS[w]
        elif w in _COUNTRIES:
            places.add(w)
            place_regions.add(w)
        elif w in _LOCATION_ISO_ALIASES:
            canon = _LOCATION_ISO_ALIASES[w]
            places.add(canon)
            place_regions.add(canon)
        else:
            places.add(w)
    regions = _extract_title_regions(title, text)
    if regions and place_regions and not regions & place_regions:
        return None
    return bool(
        (regions & place_regions)
        or any(len(p) >= 3 and _contains(text, p) for p in places)
    )


def inferred_fit(row):
    """Score one person against one opening. A verified mailbox alone cannot establish role."""
    email = row.get("review_email")
    title = (row.get("review_title") or "").removesuffix(" (job listing)").strip()
    evidence = row.get("match_evidence") or ""
    if (row.get("match_status") not in {"department_lead", "job_lead"}
            or row.get("target_role") != "hiring_manager" or row.get("email_status") != "verified"
            or not row.get("domain") or not work_email(email, row["domain"])
            or not _looks_like_person_name(row.get("review_name")) or not evidence
            or not safe_http_url(row.get("job_url")) or not row.get("title")
            or row.get("headcount_source") == "conflict" or _EXCLUDED_ROLE_RE.search(evidence)
            or any(_is_truthy(row.get(f)) for f in ("restricted", "outreach_restricted", "recipient_restricted"))):
        return None
    dept = row.get("mapped_department") or job_department(row)
    category = role_category(title)
    founder = small_company_founder(title, row)
    if not founder and (category != "dept_head" or not department_match(title, [dept], company=row)):
        return None
    scope = scope_match(title, row.get("location"))
    if scope is None:
        return None
    # A unit is independent evidence only when explicitly named on both sides.
    unit = re.search(r"\b(?:business unit|division) (?:of )?([\w ]{3,45})", title, re.I)
    unit_match = unit and _contains(_words(row.get("title")), _words(unit[0]))
    reporting = any(_words(title) == _words(t) for t in row.get("reporting_titles", ()))
    points = 45
    reasons = ["verified employer email", "founder" if founder else "management role"]
    if department_match(title, [dept], company=row):
        points += 25
        reasons.append(dept)
    if scope or unit_match:
        points += 15
        reasons.append("location" if scope else "business unit")
    if reporting:
        points += 15
        reasons.append("reporting title")
    if points < 60:
        return None
    return points, "Inferred from " + ", ".join(reasons) + ". Hiring responsibility unconfirmed."


def best_fits(rows):
    """Reject conflicting identities or restrictions across listings before ranking."""
    names, veto, fits = {}, set(), {}
    for row in rows:
        email = (row.get("review_email") or row.get("best_email") or "").strip().lower()
        domain = str(row.get("domain") or "").strip().lower()
        if not email or not domain:
            continue
        key = (email, domain)
        name = row.get("review_name") or row.get("best_contact_name")
        if name:
            norm_name = re.sub(r"\s+", " ", name.strip())
            names.setdefault(key, set()).add(_name_key(norm_name))
        if (row.get("email_status") == "invalid" or row.get("headcount_source") == "conflict"
                or any(_is_truthy(row.get(f)) for f in ("restricted", "outreach_restricted", "recipient_restricted"))):
            veto.add(key)
        fit = inferred_fit(row)
        if fit and (key not in fits or fit[0] > fits[key][0]):
            fits[key] = (*fit, row)
    return {k: v for k, v in fits.items() if k not in veto and len(names.get(k, ())) == 1}


def search_plan(company, openings, count, offset=0, limit=6):
    """Round-robin across distinct location and discipline pairs within the shared budget."""
    def clean(value):
        return re.sub(r'[^\w &.,/-]', ' ', str(value or ""))[:75].strip()

    company = clean(company)
    if not company:
        return []
    groups, reports = Counter(), {}
    for job, jd in openings:
        if jd.get("restricted") or any(role_category(c.get("title")) == "hiring_manager"
                                       for c in jd.get("candidates", ())):
            continue
        dept = clean(job_department(job))
        if dept.lower() in {"hr", "human resources", "recruiting", "other", "unknown"}:
            continue
        place = clean(job.get("location")).split(",")[0].strip()
        if place.lower() in {"hybrid", "remote", "onsite", "worldwide"}:
            place = ""
        pair = dept, place
        groups[pair] += 1
        for title in jd.get("reporting_titles", ()):
            if role_category(title) in {"dept_head", "founder", "exec"}:
                reports.setdefault(pair, clean(title))
    # Give each department a turn before searching its second office.
    offices = defaultdict(list)
    for pair in sorted(groups, key=lambda p: (p not in reports, -groups[p], p)):
        offices[pair[0]].append(pair)
    pairs = [pair for batch in zip_longest(*offices.values()) for pair in batch if pair]
    if not pairs:
        return []
    try:
        count = int(count or 0)
    except (TypeError, ValueError):
        count = 0
    rounds = [[], [], []]
    for dept, place in pairs:
        if 0 < count < 30:
            titles = ["Founder", "Co-Founder"]
        elif not dept:
            titles = []
        elif 30 <= count <= 100:
            titles = [f"Head of {dept}", "CTO" if "Engineering" in dept else "Founder", "Founder"]
        elif count > 2000:
            titles = [f"Head of {dept}", f"{dept} Business Unit Director", f"Country Manager {dept}"]
        elif count > 500:
            titles = [f"Regional Director of {dept}", f"{dept} Manager"]
        else:
            titles = [f"Head of {dept}", f"Director of {dept}", f"{dept} Manager"]
        if (dept, place) in reports and not 0 < count < 30:
            titles.insert(0, reports[dept, place])
        for i, title in enumerate(dict.fromkeys(titles)):
            if i >= len(rounds):
                break
            prefix = "site:linkedin.com/in/ " if i == 1 else ""
            rounds[i].append(f'{prefix}"{company}" "{title}"' + (f' "{place}"' if place else ""))
    queries = list(dict.fromkeys(q for batch in rounds for q in batch))
    if len(queries) > limit:
        start = offset % len(queries)
        queries = queries[start:] + queries[:start]
    return queries[:limit]
