"""Conservative publication rules shared by new listings and inventory repair."""

import re
from collections import defaultdict

import requests
from bs4 import BeautifulSoup
from urllib3.exceptions import HTTPError

from location_utils import calculate_experience_string, extract_experience_from_description
from scraper_utils import _CLOSED_HEADING, clean_text, html_to_text, requisition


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


def required_experience(source):
    if not source:
        return None, None
    return extract_experience_from_description(html_to_text(source))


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
            if response.status_code in (404, 410):
                return "gone"
            if response.status_code != 200:
                return "unknown"
            body = response.raw.read(1_000_000, decode_content=True)
    except (requests.RequestException, OSError, HTTPError):
        return "unknown"
    soup = BeautifulSoup(body, "html.parser")
    if key[0] == "smart":
        if soup.select_one("h1.job-title") and soup.select_one("#st-apply[data-sr-track=apply]"):
            return "listed"
        if not soup.select_one("#st-apply[data-sr-track=apply], div.job-sections, section.job-description"):
            if any(
                _CLOSED_HEADING.fullmatch(clean_text(h.get_text(" ", strip=True)))
                for h in soup.select("h1, h2, h4, [role=alert]")
            ):
                return "closed"
        return "unknown"
    notice = soup.select_one("div.sorry-block > h4")
    if (
        notice
        and _CLOSED_HEADING.fullmatch(clean_text(notice.get_text(" ", strip=True)))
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
