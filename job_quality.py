"""Conservative publication rules shared by new listings and inventory repair."""

import re
from collections import defaultdict

import requests
from bs4 import BeautifulSoup
from urllib3.exceptions import HTTPError

from location_utils import calculate_experience_string
from scraper_utils import html_to_text, requisition


def interleave(rows, extract_meta):
    """Give each employer a first turn per page, retaining newest-first within it."""
    groups = defaultdict(list)
    for row in rows:
        name = str(extract_meta(row).get("company_name") or "")
        groups[name.strip().casefold()].append(row)
    return [
        group[i]
        for i in range(max(map(len, groups.values()), default=0))
        for group in groups.values()
        if i < len(group)
    ]


# Match a candidate requirement, never an arbitrary number in a job description.
_YEARS = re.compile(
    r"(?<![\d.,/\-–])\b(?P<low>\d{1,2})"
    r"(?:\s*(?:[-–—]|to)\s*(?P<high>\d{1,2}))?\s*(?P<plus>\+)?\s*"
    r"(?:years?|yrs?)\b[’']?",
    re.IGNORECASE,
)
_CONTEXT = re.compile(
    r"^\s*(?:of\s+)?(?:(?:relevant|related|industry|professional|overall|total|"
    r"hands-on|prior|work|working|recruiting|practical|demonstrated|proven|Canadian or international)\s+){0,3}"
    r"(?:experience|exp\b)",
    re.IGNORECASE,
)


def required_experience(source):
    if not source:
        return None, None
    text = html_to_text(source)
    text = re.split(
        r"(?im)^\s*(?:job description|responsibilities)\s*$", text, maxsplit=1
    )[-1]
    choices = set()
    for match in _YEARS.finditer(text):
        before = text[max(0, match.start() - 100) : match.start()].lower()
        after = text[match.end() : match.end() + 100]
        if re.search(
            r"\b(?:company|(?:our\s+(?:company|team|firm)|we)\s+(?:have|has|brings?|offers?|(?:were\s+)?founded)|"
            r"we've|combined|collective|founded|over the last|"
            r"next|past|up to|under|maximum|less than)\b[^.!?\n]*$",
            before,
        ):
            continue
        if not (
            _CONTEXT.search(after)
            or re.search(
                r"\b(?:overall |work |relevant )?experience\s*[:\-]?\s*$", before
            )
        ):
            continue
        if re.search(
            r"\b(?:preferred|optional|desirable|a plus)\b",
            re.split(r"\n|[.!?](?:\s|$)", after, maxsplit=1)[0],
            re.IGNORECASE,
        ):
            continue
        low = int(match["low"])
        high = int(match["high"]) if match["high"] else None
        if low > 40 or (high is not None and not low <= high <= 40):
            continue
        # "8–12+" specifies no hard upper bound.
        choices.add((low, None if match["plus"] else high))
    return choices.pop() if len(choices) == 1 else (None, None)


def experience_patch(row, source):
    if (
        row.get("min_ex") is not None
        or row.get("max_ex") is not None
        or row.get("experience_range")
    ):
        return {}
    low, high = required_experience(source)
    if low is None:
        return {}
    return {
        "min_ex": low,
        "max_ex": high,
        "experience_range": calculate_experience_string(low, high),
    }


def security_role(title, department=None):
    return bool(
        re.search(
            r"\b(?:cyber[ -]?security|information security|soc analyst|"
            r"security operations|security analyst.*incident response)\b",
            f"{title or ''} {department or ''}",
            re.IGNORECASE,
        )
    )


def listing_status(url):
    # Never follow a redirect or issue a request to an arbitrary stored host.
    key = requisition(url)
    if not key:
        return "unknown"
    try:
        with requests.get(
            url, timeout=(4, 10), allow_redirects=False, stream=True
        ) as response:
            if response.status_code != 200:
                return "unknown"
            body = response.raw.read(1_000_000, decode_content=True)
    except (requests.RequestException, OSError, HTTPError):
        return "unknown"
    soup = BeautifulSoup(body, "html.parser")
    if key[0] == "smart":
        if soup.select_one("h1.job-title") and soup.select_one("#st-apply[data-sr-track=apply]"):
            return "listed"
        return "unknown"
    notice = soup.select_one("div.sorry-block > h4")
    if (
        notice
        and notice.get_text(strip=True) == "This job posting is no longer available."
        and not soup.select_one(
            "div.cw-jobdescription, #spandesc, .cw-crawlable-job, div.job-dec-block_new, div.temp4-content, div.tem3ContentBlock"
        )
    ):
        return "closed"
    if soup.select_one(".cw-crawlable-job > h1") and soup.select_one(
        ".cw-crawlable-job > h2 ~ p"
    ):
        return "listed"
    return "unknown"
