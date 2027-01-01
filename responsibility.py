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
_BENELUX = {"belgium", "netherlands", "luxembourg"}
_BALTICS = {"estonia", "latvia", "lithuania"}
_DACH = {"germany", "austria", "switzerland"}
_UKI = {"united kingdom", "ireland"}
_EUROPE = _NORDIC | _BENELUX | _BALTICS | _DACH | _UKI | {
    "france", "poland", "spain", "italy", "portugal", "czechia",
    "hungary", "romania", "greece",
}
_EMEA = _EUROPE | {
    "united arab emirates", "saudi arabia", "south africa", "israel", "egypt",
    "qatar", "nigeria", "kenya", "turkey",
}
_APAC = {
    "india", "australia", "new zealand", "singapore", "japan", "china",
    "south korea", "malaysia", "indonesia", "philippines", "vietnam",
    "thailand", "taiwan",
}
_NORTH_AMERICA = {"united states", "canada", "mexico"}
_LATAM = {"brazil", "mexico", "argentina", "chile", "colombia"}
_COUNTRIES = _EMEA | _APAC | _NORTH_AMERICA | _LATAM
_MACRO_REGIONS = {
    "nordic": _NORDIC, "nordics": _NORDIC, "scandinavia": _NORDIC, "scandinavian": _NORDIC,
    "benelux": _BENELUX, "baltics": _BALTICS, "baltic": _BALTICS,
    "dach": _DACH, "d a ch": _DACH,
    "uki": _UKI, "uk i": _UKI,
    "europe": _EUROPE, "eu": _EUROPE,
    "emea": _EMEA,
    "apac": _APAC, "asia pacific": _APAC, "anz": {"australia", "new zealand"},
    "sea": {"singapore", "malaysia", "indonesia", "philippines", "vietnam", "thailand"},
    "north america": _NORTH_AMERICA,
    "latam": _LATAM, "latin america": _LATAM,
}
_GLOBAL_SCOPE_WORDS = {"global", "worldwide", "international"}
_CITY_COUNTRY_ALIASES = {
    "stockholm": "sweden", "gothenburg": "sweden", "malmo": "sweden", "malmö": "sweden",
    "oslo": "norway", "bergen": "norway", "trondheim": "norway",
    "copenhagen": "denmark", "aarhus": "denmark",
    "helsinki": "finland", "espoo": "finland", "tampere": "finland",
    "berlin": "germany", "munich": "germany", "münchen": "germany", "hamburg": "germany",
    "frankfurt": "germany", "stuttgart": "germany", "cologne": "germany", "düsseldorf": "germany",
    "vienna": "austria", "zurich": "switzerland", "zürich": "switzerland", "geneva": "switzerland",
    "paris": "france", "lyon": "france", "amsterdam": "netherlands", "rotterdam": "netherlands",
    "brussels": "belgium", "dublin": "ireland", "london": "united kingdom",
    "manchester": "united kingdom", "edinburgh": "united kingdom", "madrid": "spain",
    "barcelona": "spain", "milan": "italy", "rome": "italy", "lisbon": "portugal",
    "warsaw": "poland", "prague": "czechia", "dubai": "united arab emirates",
    "bengaluru": "india", "bangalore": "india", "mumbai": "india", "delhi": "india",
    "new delhi": "india", "gurugram": "india", "gurgaon": "india", "noida": "india",
    "hyderabad": "india", "chennai": "india", "pune": "india", "kolkata": "india",
    "jaipur": "india", "ahmedabad": "india",
    "new york": "united states", "san francisco": "united states", "austin": "united states",
    "boston": "united states", "seattle": "united states", "chicago": "united states",
    "los angeles": "united states", "toronto": "canada", "vancouver": "canada",
    "sydney": "australia", "melbourne": "australia", "singapore": "singapore",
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
# Exclude ambiguous 2-letter codes that collide with common titles/US states (IT, SE=Sales/Systems Eng, CA, IN, DE).
_AMBIGUOUS_TITLE_ISO = frozenset({"it", "se", "ca", "in", "de"})
_TITLE_ISO_CODES = {
    code.upper(): country for code, country in _LOCATION_ISO_ALIASES.items()
    if len(code) == 2 and code.isalpha() and code not in _AMBIGUOUS_TITLE_ISO
}
_US_STATE_CODES = frozenset({
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id", "il", "in",
    "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv",
    "nh", "nj", "nm", "ny", "nc", "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn",
    "tx", "ut", "vt", "va", "wa", "wv", "wi", "wy", "dc",
})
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
    for city, country in _CITY_COUNTRY_ALIASES.items():
        if _contains(text, city):
            regions.add(country)
    for seg in re.split(r"[,;/|()]", str(raw_title or "")):
        token = seg.strip()
        if token in _TITLE_ISO_CODES:
            regions.add(_TITLE_ISO_CODES[token])
        elif token == "SE" and not re.search(
            r"\b(?:of\s+SE|SE\s+(?:manager|director|lead|head|team)|sales\s+eng|systems\s+eng|software\s+eng)\b",
            str(raw_title or ""), re.I,
        ):
            regions.add("sweden")
    return regions


def scope_match(title, location):
    """Return None on explicit country conflict. Never infer location from a query."""
    text = _words(title)
    if any(_contains(text, g) for g in _GLOBAL_SCOPE_WORDS):
        return True
    places = set()
    place_regions = set()
    loc_parts = [p for p in re.split(r"[,;/|()]", str(location or "")) if p.strip()]
    has_us = any(_words(_WORK_MODE_SUFFIX_RE.sub("", p)) in {"us", "u s", "usa", "u s a", "united states", "united states of america"} for p in loc_parts)
    for raw_part in loc_parts:
        cleaned = _WORK_MODE_SUFFIX_RE.sub("", raw_part)
        w = _words(cleaned)
        if not w or w in {"remote", "hybrid", "onsite", "on site", "global", "worldwide", "multiple locations"}:
            continue
        if w in _MACRO_REGIONS:
            place_regions |= _MACRO_REGIONS[w]
        elif w in _COUNTRIES:
            places.add(w)
            place_regions.add(w)
        elif has_us and w in _US_STATE_CODES:
            places.add(w)
            place_regions.add("united states")
        elif w in _LOCATION_ISO_ALIASES:
            canon = _LOCATION_ISO_ALIASES[w]
            places.add(canon)
            place_regions.add(canon)
        else:
            places.add(w)
            if w in _CITY_COUNTRY_ALIASES:
                place_regions.add(_CITY_COUNTRY_ALIASES[w])
    regions = _extract_title_regions(title, text)
    if regions and place_regions and not regions & place_regions:
        return None
    return bool(
        (regions & place_regions)
        or any(len(p) >= 3 and _contains(text, p) for p in places)
    )


def _canonical_name(raw_name):
    """NFKD-fold and strip honorifics/middle initials for consistent identity comparison."""
    cleaned = re.sub(r"^(?:dr|mr|mrs|ms|prof)\.?\s+", "", str(raw_name or "").strip(), flags=re.I)
    cleaned = re.sub(r"\s+", " ", cleaned)
    key = _name_key(cleaned)
    return key


def _names_compatible(name_keys):
    """Allow formatting/initial variants ('Alice Martin' vs 'A. Martin' / 'Alice M. Martin') for one person."""
    if not name_keys:
        return False
    if len(name_keys) == 1:
        return True
    parts_list = [k.split(".") for k in name_keys if k]
    if not parts_list:
        return False
    # Require same surname and compatible first name (exact or single-letter initial).
    surnames = {p[-1] for p in parts_list if len(p) >= 2}
    if len(surnames) != 1:
        return False
    firsts = {p[0] for p in parts_list}
    if len(firsts) == 1:
        return True
    longest = max(firsts, key=len)
    return len(longest) >= 2 and all(f == longest or (len(f) == 1 and longest.startswith(f)) for f in firsts)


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
    dept_matched = department_match(title, [dept], company=row)
    category = role_category(title)
    founder = small_company_founder(title, row)
    if not founder and (category != "dept_head" or not dept_matched):
        return None
    scope = scope_match(title, row.get("location"))
    if scope is None:
        return None
    # A unit is independent evidence only when explicitly named on both sides.
    unit = re.search(r"\b(?:business unit|division) (?:of )?([\w ]{3,45})", title, re.I)
    unit_match = unit and (
        _contains(_words(row.get("title")), _words(unit[0]))
        or _contains(_words(dept), _words(unit[1]))
    )
    reporting = any(_words(title) == _words(t) for t in row.get("reporting_titles", ()))
    single_office = bool(row.get("single_office")) or row.get("office_count") == 1
    points = 45
    reasons = ["verified employer email", "founder" if founder else "management role"]
    if dept_matched:
        points += 25
        reasons.append(dept)
    elif founder:
        points += 15
        reasons.append("small company (30-100)")
    if scope or unit_match or single_office:
        points += 15
        reasons.append("location" if scope else ("business unit" if unit_match else "single office"))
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
            names.setdefault(key, set()).add(_canonical_name(name))
        if (row.get("email_status") == "invalid" or row.get("headcount_source") == "conflict"
                or any(_is_truthy(row.get(f)) for f in ("restricted", "outreach_restricted", "recipient_restricted"))):
            veto.add(key)
        fit = inferred_fit(row)
        if fit and (key not in fits or fit[0] > fits[key][0]):
            fits[key] = (*fit, row)
    return {k: v for k, v in fits.items() if k not in veto and _names_compatible(names.get(k, ()))}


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
        place = re.sub(r"^(?:hybrid|remote|onsite|on[- ]site)\s*[-–—:/]\s*", "", place, flags=re.I)
        place = _WORK_MODE_SUFFIX_RE.sub("", place).strip()
        if place.lower() in {"hybrid", "remote", "onsite", "on site", "worldwide", "global", "multiple locations", "various"}:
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
        if count <= 0:
            titles = ["Founder", f"Head of {dept}", "Co-Founder"] if dept else ["Founder", "Co-Founder"]
        elif count < 30:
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
