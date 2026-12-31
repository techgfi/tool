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
_COUNTRIES = _NORDIC | {"germany", "austria", "switzerland", "france", "netherlands",
                        "poland", "spain", "italy", "belgium", "ireland", "united kingdom"}


def _words(value):
    return " ".join(re.findall(r"[^\W_]+", str(value or "").casefold()))


def _contains(text, phrase):
    return bool(phrase) and f" {phrase} " in f" {text} "


def scope_match(title, location):
    """Return None on explicit country conflict. Never infer location from a query."""
    text = _words(title)
    places = {_words(p) for p in re.split(r"[,;/|]", str(location or ""))}
    places -= {"", "remote", "hybrid", "onsite", "on site", "europe", "global", "worldwide"}
    regions = {c for c in _COUNTRIES if _contains(text, c)}
    if _contains(text, "nordics") or _contains(text, "nordic"):
        regions |= _NORDIC
    if regions and places & _COUNTRIES and not regions & places:
        return None
    return bool(regions & places or any(len(p) >= 3 and _contains(text, p) for p in places))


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
    dept = job_department(row) or row.get("mapped_department")
    category = role_category(title)
    founder = small_company_founder(title, row)
    if not founder and (category != "dept_head" or not department_match(title, [dept])):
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
    if department_match(title, [dept]):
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
        if not email:
            continue
        name = row.get("review_name") or row.get("best_contact_name")
        if name:
            names.setdefault(email, set()).add(_name_key(name.strip()))
        if (row.get("email_status") == "invalid" or row.get("headcount_source") == "conflict"
                or any(_is_truthy(row.get(f)) for f in ("restricted", "outreach_restricted", "recipient_restricted"))):
            veto.add(email)
        fit = inferred_fit(row)
        if fit and (email not in fits or fit[0] > fits[email][0]):
            fits[email] = (*fit, row)
    return {k: v for k, v in fits.items() if k not in veto and len(names[k]) == 1}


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
    count = int(count or 0)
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
