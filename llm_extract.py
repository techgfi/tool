"""Free small-LLM fallback extraction with pure-Python hard grounding.

Zero side effects on import: no environment reads, no Groq client creation,
and no network calls happen unless an extractor is explicitly invoked with
configured API keys (or an injected client).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
import unicodedata
from types import SimpleNamespace

import requests
from collections import defaultdict
from typing import Any, Mapping, MutableMapping

from bs4 import BeautifulSoup

from contact_matching import (
    _EXCLUDED_ROLE_RE,
    _FOUNDER_RE,
    _JD_RECRUITER_RE,
    _NAME_SEQUENCE_RE,
    _brand_label,
    _clean_email,
    _looks_like_person_name,
    is_boilerplate_email,
    is_generic_email,
    role_category,
    work_email,
)

PROMPT_VERSION = "v1"
DEFAULT_MODELS = ("openai/gpt-oss-20b", "qwen/qwen3.8-27b")
GOOGLE_PRIMARY_MODEL = "gemma-4-26b-a4b-it"
GOOGLE_FALLBACK_MODEL = "gemini-3.5-flash-lite"
DEFAULT_MAX_CALLS = 50
DEFAULT_MAX_CHARS = 7500
DEFAULT_TIMEOUT = 30
DEFAULT_MAX_TOKENS = 1536
DEFAULT_COOLDOWN_SECONDS = 60
MAX_EMPLOYEES = 5_000_000

MAX_PEOPLE_PER_RESPONSE = 25
MAX_HEADCOUNT_CLAIMS_PER_RESPONSE = 15

ALLOWED_ROLE_KINDS = (
    "founder",
    "hiring_manager",
    "dept_lead",
    "exec",
    "recruiter",
    "hr",
    "other",
)
_ROLE_KIND_ALIASES = {
    "founder": "founder",
    "co_founder": "founder",
    "co-founder": "founder",
    "cofounder": "founder",
    "hiring_manager": "hiring_manager",
    "hiring manager": "hiring_manager",
    "reporting_manager": "hiring_manager",
    "manager": "hiring_manager",
    "dept_lead": "dept_lead",
    "dept_head": "dept_lead",
    "department_lead": "dept_lead",
    "department_head": "dept_lead",
    "head": "dept_lead",
    "exec": "exec",
    "executive": "exec",
    "c_suite": "exec",
    "c-suite": "exec",
    "recruiter": "recruiter",
    "talent": "recruiter",
    "talent_acquisition": "recruiter",
    "talent acquisition": "recruiter",
    "hr": "hr",
    "human_resources": "hr",
    "human resources": "hr",
    "people": "hr",
    "other": "other",
}

ALLOWED_DEPARTMENTS = (
    "HR",
    "Marketing",
    "Sales",
    "Customer Success",
    "Finance",
    "Product",
    "EHS",
    "Civil Engineering",
    "Electrical Engineering",
    "Mechanical Engineering",
    "Design",
    "Data",
    "IT",
    "Engineering",
    "Supply Chain",
    "Sustainability",
    "Legal",
    "Operations",
)
_DEPARTMENT_MAP = {dept.casefold(): dept for dept in ALLOWED_DEPARTMENTS}
_DEPARTMENT_MAP.update({
    "human resources": "HR",
    "talent": "HR",
    "people": "HR",
    "people & culture": "HR",
    "people and culture": "HR",
    "information technology": "IT",
    "cybersecurity": "IT",
    "esg": "Sustainability",
    "carbon": "Sustainability",
    "hse": "EHS",
    "hseq": "EHS",
    "health and safety": "EHS",
    "health & safety": "EHS",
    "business development": "Sales",
    "communications": "Marketing",
    "pr": "Marketing",
    "growth": "Marketing",
    "accounting": "Finance",
    "procurement": "Supply Chain",
    "logistics": "Supply Chain",
    "structural engineering": "Civil Engineering",
    "geotechnical engineering": "Civil Engineering",
    "piping engineering": "Mechanical Engineering",
    "power systems": "Electrical Engineering",
    "analytics": "Data",
    "data science": "Data",
    "machine learning": "Data",
    "software engineering": "Engineering",
    "software": "Engineering",
    "platform engineering": "Engineering",
    "devops": "Engineering",
    "ux": "Design",
    "ui": "Design",
    "product design": "Design",
    "customer support": "Customer Success",
    "customer service": "Customer Success",
    "ops": "Operations",
})

_SYSTEM_PROMPT = (
    "You are a strict information extractor. Extract ONLY facts literally written "
    "in the provided text. Never guess, infer emails, invent headcount midpoints, "
    "or copy outside knowledge. Return valid JSON only."
)

_HONORIFIC_RE = re.compile(r"^(?:dr|prof|mr|mrs|ms|mx)\.?\s+", re.I)
_NORDIC_RECRUITER_RE = re.compile(r"\b(?:rekryter\w*|rekrytoin\w*|rekrutter\w*)\b", re.I)
_ASSISTANT_OR_FO_RE = re.compile(
    r"\b(?:assistant to|office of|chief of staff to|founder['’]s office|"
    r"founder in residence)\b",
    re.I,
)
_EMAIL_TOKEN_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}\b")

_TIER_A_RE = re.compile(
    r"(?:mailto:|"
    r"\breport(?:s|ing)?\s+(?:directly\s+)?to\b|"
    r"\bberichtet\s+an\b|\brapporterar\s+till\b|\brel[eè]ve\s+de\b|"
    r"\bhiring\s+manager\b|\brecruiting\s+manager\b|\brecruiter\b|"
    r"\btalent\s+acquisition\b|\bansprechpartner(?:in)?\b|\bkontaktperson\b|"
    r"\brekryter(?:are|ing)?\b|\bdirect\s+manager\b)",
    re.I,
)
_TIER_B_RE = re.compile(
    r"\b(?:co[\s\-]?founder|founder|founding\s+partner|ceo|cto|coo|cfo|cmo|"
    r"chief\s+executive|managing\s+director|gesch[aä]ftsf[uü]hrer(?:in)?|"
    r"gr[uü]nder(?:in)?|mitgr[uü]nder(?:in)?|head\s+of|director\s+of|"
    r"vp\s+of|vice\s+president|reach\s+out|questions?\s+(?:about|regarding)|"
    r"send\s+your\s+(?:cv|resume)|apply\s+directly|contact\s+us|get\s+in\s+touch|"
    r"kontakt|fr[aå]gor|for\s+more\s+information)\b",
    re.I,
)
_TIER_C_RE = re.compile(
    r"\b(?:employees?|headcount|workforce|staff|colleagues?|team\s+of\s+\d+|"
    r"team\s+members?|people\s+across|strong\s+team|we\s+are\s+(?:a\s+)?(?:team\s+of\s+)?\d+|"
    r"mitarbeiter(?:innen|n)?|besch[aä]ftigte(?:n)?|anst[aä]llda|"
    r"medarbetare|salari[eé]s?|collaborateurs?|employ[eé]s?)\b",
    re.I,
)

_STRONG_HEADCOUNT_NOUN_RE = re.compile(
    r"\b(?:employees?|headcount|workforce|staff|team\s+members?|team\s+of|"
    r"colleagues?|co[\-\s]?workers?|fte(?:s)?|mitarbeiter(?:innen|n)?|"
    r"besch[aä]ftigte(?:n)?|anst[aä]llda|medarbetare|salari[eé]s?|"
    r"collaborateurs?|employ[eé]s?|work\s+force|personnel)\b",
    re.I,
)
_HEADCOUNT_CUE_RE = re.compile(
    _STRONG_HEADCOUNT_NOUN_RE.pattern
    + r"|\b(?:people|engineers?|specialists?|professionals?|talents?|experts?|"
    r"builders?|members?|persons?|humans?|strong|company\s+of|org\s+of|"
    r"organization\s+of|startup\s+of|group\s+of|size)\b",
    re.I,
)
_NON_HEADCOUNT_ONLY_RE = re.compile(
    r"\b(?:years?|yrs?|months?|weeks?|days?|hours?|usd|eur|gbp|inr|sek|nok|dkk|chf|"
    r"dollars?|euros?|pounds?|salary|compensation|bonus|equity|funding|raised|"
    r"valuation|revenue|arr|mrr|customers?|clients?|users?|subscribers?|projects?|"
    r"countries|offices?|sites?|plants?|facilities|mw|gw|kw|mwh|gwh|kwh|tco2e?|"
    r"co2|tons?|tonnes?|acres?|hectares?|percent|experience|founded|established|"
    r"since|copyright|patients?|students?|downloads?|partners?)\b|[$€£₹%©]",
    re.I,
)
_YEAR_PREFIX_RE = re.compile(
    r"(?:\b(?:in|since|founded(?:\s+in)?|established(?:\s+in)?|est\.?|from|copyright|until|by)\s+|©\s*)$",
    re.I,
)
_FLOOR_RE = re.compile(
    r"(?:\d[\d,.\s\u00a0]*[km]?\s*\+)|"
    r"\b(?:over|more\s+than|at\s+least|above|upwards\s+of|north\s+of|greater\s+than|"
    r"[uü]ber|mehr\s+als|mindestens|[oö]ver|mer\s+[aä]n|plus\s+de|au\s+moins|exceeds?|exceeding)\b|"
    r"(?:>=|≥|>)\s*\d",
    re.I,
)
_CEILING_RE = re.compile(
    r"\b(?:under|fewer\s+than|less\s+than|up\s+to|below|no\s+more\s+than|at\s+most|"
    r"unter|weniger\s+als|bis\s+zu|mindre\s+[aä]n|moins\s+de|maximum\s+of|max\.?)\b|"
    r"(?:<=|≤|<)\s*\d",
    re.I,
)
_TIGHT_FLOOR_PREFIX_RE = re.compile(
    r"(?:\b(?:over|more\s+than|at\s+least|above|upwards\s+of|north\s+of|greater\s+than|"
    r"[uü]ber|mehr\s+als|mindestens|[oö]ver|mer\s+[aä]n|plus\s+de|au\s+moins|exceeds?|exceeding)|"
    r">=|≥|>)\s*$",
    re.I,
)
_TIGHT_STRICT_CEILING_PREFIX_RE = re.compile(
    r"(?:\b(?:under|fewer\s+than|less\s+than|below|unter|weniger\s+als|"
    r"mindre\s+[aä]n|moins\s+de)|(?<![=<>≤≥])<)\s*$",
    re.I,
)
_TIGHT_CEILING_PREFIX_RE = re.compile(
    r"(?:\b(?:under|fewer\s+than|less\s+than|up\s+to|below|no\s+more\s+than|at\s+most|"
    r"unter|weniger\s+als|bis\s+zu|mindre\s+[aä]n|moins\s+de|maximum\s+of|max\.?)|"
    r"<=|≤|<)\s*$",
    re.I,
)
_NON_HEADCOUNT_AFTER_RE = re.compile(
    r"^\s*(?:years?|yrs?|months?|weeks?|days?|hours?|customers?|clients?|users?|"
    r"subscribers?|projects?|countries|offices?|sites?|plants?|facilities|"
    r"mw|gw|kw|mwh|gwh|kwh|tco2e?|co2|tons?|tonnes?|acres?|hectares?|percent|%|"
    r"usd|eur|gbp|inr|sek|nok|dkk|chf|dollars?|euros?|pounds?|million\s+dollars?|"
    r"billion|patients?|students?|downloads?|partners?)\b",
    re.I,
)
_GENERIC_MAILBOX_PARTS = frozenset({
    "info", "hr", "team", "eng", "engineering", "sales", "ops", "operations",
    "support", "lead", "head", "admin", "contact", "career", "careers", "jobs",
    "talent", "office", "press", "media", "hello", "hi", "mail", "founder",
    "founders", "ceo", "cto", "coo", "cfo", "hiring", "recruit", "recruiting",
})
_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d{1,3}(?:[,\u00a0 ]\d{3})+|\d{1,3}(?:\.\d{3})+|\d+(?:\.\d+)?)"
    r"\s*(million|mn|m|k)?\b",
    re.I,
)
_THINK_TAG_RE = re.compile(r"<(?:think|reasoning)>.*?</(?:think|reasoning)>", re.I | re.S)
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.I | re.S)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


class LLMBudget:
    """Thread-safe shared per-run LLM call cap."""

    def __init__(self, max_calls: int = DEFAULT_MAX_CALLS):
        self.max_calls = max(0, int(max_calls))
        self._calls_made = 0
        self._lock = threading.Lock()

    @property
    def calls_made(self) -> int:
        with self._lock:
            return self._calls_made

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, self.max_calls - self._calls_made)

    def can_call(self) -> bool:
        with self._lock:
            return self._calls_made < self.max_calls

    def consume(self, count: int = 1) -> bool:
        if count <= 0:
            return True
        with self._lock:
            if self._calls_made + count > self.max_calls:
                return False
            self._calls_made += count
            return True

    def refund(self, count: int = 1) -> None:
        if count <= 0:
            return
        with self._lock:
            self._calls_made = max(0, self._calls_made - count)


def _empty_result(status: str, *, calls_made: int = 0, reason: str | None = None) -> dict[str, Any]:
    return {
        "people": [],
        "excluded_people": [],
        "headcount_claims": [],
        "size_bands": [],
        "claims": [],
        "department_hint": None,
        "status": status,
        "calls_made": calls_made,
        "reason": reason,
        "dropped": {
            "names": 0,
            "emails": 0,
            "quotes": 0,
            "headcount": 0,
            "reporting_evidence": 0,
            "department": 0,
        },
    }


def _norm_ws(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _fold(text: Any) -> str:
    if not text:
        return ""
    s = str(text)
    s = s.replace("\u2019", "'").replace("\u2018", "'")
    s = s.replace("\u201c", '"').replace("\u201d", '"')
    s = s.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
    return _norm_ws(s).casefold()


def _contains_phrase(haystack_folded: str, needle: Any) -> bool:
    needle_folded = _fold(needle)
    if not haystack_folded or not needle_folded or "[...]" in needle_folded:
        return False
    prefix = r"(?<!\w)" if needle_folded[0].isalnum() else ""
    suffix = r"(?!\w)" if needle_folded[-1].isalnum() else ""
    return bool(re.search(prefix + re.escape(needle_folded) + suffix, haystack_folded))


def _contains_email_literal(raw_text: str, email: str) -> bool:
    if not raw_text or not email:
        return False
    pattern = (
        r"(?<![A-Za-z0-9._%+\-])"
        + re.escape(email)
        + r"(?![A-Za-z0-9%+\-]|\.[A-Za-z0-9])"
    )
    return bool(re.search(pattern, raw_text, re.I))


def prepare_source_text(raw_text: Any) -> str:
    """Strip HTML cleanly while preserving line breaks and literal mailto emails."""
    text = str(raw_text or "")
    if not text.strip():
        return ""
    if "<" in text and ">" in text:
        soup = BeautifulSoup(text, "html.parser")
        for tag in soup(["script", "style", "noscript", "template"]):
            tag.decompose()
        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"]).strip()
            if href.lower().startswith("mailto:"):
                addr = _clean_email(href)
                if addr and addr not in anchor.get_text(" ").lower():
                    anchor.append(" " + addr)
        for block in soup.find_all([
            "p", "div", "li", "br", "tr", "section", "article", "header", "footer",
            "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd", "hr", "address",
        ]):
            block.insert_before("\n")
            block.insert_after("\n")
        text = soup.get_text(" ")
    lines = [_norm_ws(line) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _slice_long_line(line: str, max_chars: int) -> str:
    """Keep header, keyword snippets, and footer when one line exceeds max_chars."""
    if len(line) <= max_chars:
        return line
    sep = "\n[...]\n"
    if max_chars <= 40:
        return line[:max_chars]
    head_len = max(1, max_chars // 4)
    tail_len = max(1, max_chars // 3)
    budget_mid = max_chars - head_len - tail_len - len(sep) * 2
    head = line[:head_len].rstrip()
    tail = line[-tail_len:].lstrip()
    if budget_mid <= 40:
        return line[: max_chars - tail_len - len(sep)].rstrip() + sep + tail
    spans: list[tuple[int, int]] = []
    middle = line[head_len : len(line) - tail_len]
    for pat in (_EMAIL_TOKEN_RE, _TIER_A_RE, _TIER_B_RE, _TIER_C_RE):
        for m in pat.finditer(middle):
            start = max(0, m.start() - 80)
            end = min(len(middle), m.end() + 120)
            spans.append((start, end))
    if not spans:
        return head + sep + tail
    spans.sort()
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1] + 20:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    picked: list[str] = []
    used = 0
    for s, e in merged:
        chunk = middle[s:e].strip()
        cost = len(chunk) + len(sep)
        if used + cost > budget_mid:
            rem = budget_mid - used - len(sep)
            if rem >= 30:
                picked.append(chunk[:rem].rstrip())
            break
        picked.append(chunk)
        used += cost
    if not picked:
        return head + sep + tail
    return head + sep + sep.join(picked) + sep + tail


def select_extraction_window(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Select header, footer, contact, reporting-line, and headcount lines within budget."""
    prepared = prepare_source_text(text)
    if not prepared or max_chars <= 0:
        return ""
    if len(prepared) <= max_chars:
        return prepared

    lines = prepared.splitlines()
    if len(lines) == 1:
        return _slice_long_line(lines[0], max_chars)

    sep = "\n[...]\n"
    selected: set[int] = set()

    def _rendered_len(indices: set[int]) -> int:
        if not indices:
            return 0
        ordered = sorted(indices)
        total = len(lines[ordered[0]])
        for prev, curr in zip(ordered, ordered[1:]):
            total += len(lines[curr]) + (len(sep) if curr > prev + 1 else 1)
        return total

    def _try_add(idx: int, cap: int | None = None) -> bool:
        if idx < 0 or idx >= len(lines) or idx in selected:
            return False
        selected.add(idx)
        limit = max_chars if cap is None else min(max_chars, cap)
        if _rendered_len(selected) > limit:
            selected.remove(idx)
            return False
        return True

    header_budget = max(250, int(max_chars * 0.18))
    footer_budget = max(350, int(max_chars * 0.24))

    # 1. Header lines (intro, role context, reporting lines near top).
    header_used = 0
    for idx in range(len(lines)):
        if header_used >= header_budget and selected:
            break
        if _try_add(idx, header_budget + 120):
            header_used += len(lines[idx]) + 1
        else:
            break

    # 2. Footer lines (contact section / apply instructions often sit at the bottom).
    base_len = _rendered_len(selected)
    footer_cap = min(max_chars, base_len + footer_budget + 250)
    footer_used = 0
    for idx in range(len(lines) - 1, -1, -1):
        if footer_used >= footer_budget and footer_used > 0:
            break
        if idx in selected:
            continue
        before = _rendered_len(selected)
        if _try_add(idx, footer_cap):
            footer_used += _rendered_len(selected) - before
            if footer_used >= footer_budget:
                break
        elif footer_used > 0:
            break

    # 3. Priority middle lines.
    scored: list[tuple[int, int]] = []
    for idx, line in enumerate(lines):
        if idx in selected:
            continue
        score = 0
        if _EMAIL_TOKEN_RE.search(line) or _TIER_A_RE.search(line):
            score = 3
        elif _TIER_B_RE.search(line):
            score = 2
        elif _TIER_C_RE.search(line):
            score = 1
        if score:
            scored.append((score, idx))

    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    anchor_indices: list[int] = []
    for score, idx in scored:
        if _try_add(idx) and score >= 2:
            anchor_indices.append(idx)

    # 4. Immediate neighbor lines around high-priority anchors (multi-line Name/Title/Email blocks).
    for idx in anchor_indices:
        _try_add(idx - 1)
        _try_add(idx + 1)

    if not selected:
        return _slice_long_line(lines[0], max_chars)

    ordered = sorted(selected)
    out = [lines[ordered[0]]]
    for prev, curr in zip(ordered, ordered[1:]):
        out.append(sep if curr > prev + 1 else "\n")
        out.append(lines[curr])
    result = "".join(out)
    if len(result) > max_chars:
        return _slice_long_line(prepared, max_chars)
    return result


def _cache_key(
    window_text: str,
    *,
    kind: str,
    domain: str,
    job_title: str,
) -> str:
    payload = "|".join([
        PROMPT_VERSION,
        (kind or "jd").strip().lower(),
        (domain or "").strip().lower(),
        _norm_ws(job_title).casefold(),
        _norm_ws(window_text),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_prompt(
    window_text: str,
    *,
    kind: str,
    domain: str,
    company_name: str,
    job_title: str,
) -> str:
    source_label = "job description" if kind == "jd" else "company About/Team page excerpt"
    depts = ", ".join(ALLOWED_DEPARTMENTS)
    return (
        f"Extract structured outreach facts from this {source_label}.\n"
        f"Company: {company_name or 'unknown'}\n"
        f"Domain: {domain or 'unknown'}\n"
        f"Job title: {job_title or 'none'}\n\n"
        "Return a single JSON object with EXACTLY these keys:\n"
        "{\n"
        '  "people": [\n'
        "    {\n"
        '      "name": "exact full name verbatim from text",\n'
        '      "title": "role/title from text",\n'
        '      "role_kind": "founder|hiring_manager|dept_lead|exec|recruiter|hr|other",\n'
        '      "department": "one of the allowed departments or null",\n'
        '      "email": "email ONLY if literally written in text, else null",\n'
        '      "reporting_evidence": "verbatim reporting-line phrase or null",\n'
        '      "quote": "short verbatim supporting substring from text"\n'
        "    }\n"
        "  ],\n"
        '  "headcount_claims": [\n'
        "    {\n"
        '      "raw_text": "exact verbatim headcount phrase from text",\n'
        '      "min": 10,\n'
        '      "max": 25,\n'
        '      "quote": "short verbatim supporting substring from text"\n'
        "    }\n"
        "  ],\n"
        '  "department_hint": "normalized department or null"\n'
        "}\n\n"
        f"Allowed departments: {depts}\n"
        "Rules:\n"
        "- Only copy people, emails, quotes, and numbers literally present in TEXT.\n"
        "- For open-ended counts like '50+ employees' or 'over 50 people', set min=50 and max=null.\n"
        "- Never invent midpoints, emails, or people. If nothing is found, return empty arrays and null.\n"
        "- Label recruiters, TA, and HR people as role_kind 'recruiter' or 'hr'.\n\n"
        f"TEXT:\n<<<\n{window_text}\n>>>"
    )


def _extract_balanced_object(text: str) -> str | None:
    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escape = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
        start = text.find("{", start + 1)
    return None


def parse_llm_json(raw: Any) -> dict[str, Any] | None:
    """Robustly parse a JSON object from LLM text, stripping fences/wrappers."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = _THINK_TAG_RE.sub("", raw).strip()
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    candidates = [cleaned]
    balanced = _extract_balanced_object(cleaned)
    if balanced and balanced != cleaned:
        candidates.append(balanced)

    for cand in candidates:
        for attempt in (cand, _TRAILING_COMMA_RE.sub(r"\1", cand)):
            try:
                parsed = json.loads(attempt)
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def _normalize_department(raw: Any) -> tuple[str | None, bool]:
    if raw is None:
        return None, False
    value = _norm_ws(raw)
    if not value or value.casefold() in {"none", "null", "n/a", "unknown"}:
        return None, False
    mapped = _DEPARTMENT_MAP.get(value.casefold())
    if mapped:
        return mapped, False
    return None, True


def _normalize_role_kind(raw: Any) -> str:
    if not raw:
        return "other"
    key = _norm_ws(raw).casefold().replace("-", "_")
    return _ROLE_KIND_ALIASES.get(key) or _ROLE_KIND_ALIASES.get(key.replace("_", " ")) or "other"


def _strip_outer_quotes(text: str) -> str:
    s = _norm_ws(text)
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {'"', "'"}:
        return s[1:-1].strip()
    if len(s) >= 2 and s[0] == "\u201c" and s[-1] == "\u201d":
        return s[1:-1].strip()
    return s


def _strip_honorific(name: str) -> str:
    return _HONORIFIC_RE.sub("", _norm_ws(name)).strip()


def _brand_tokens(domain: str = "", company_name: str = "") -> tuple[str, ...]:
    tokens: list[str] = []
    label = _brand_label(domain)
    if label and len(label) >= 4:
        tokens.append(label.casefold())
    for tok in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9]{4,}", company_name or ""):
        tokens.append(tok.casefold())
    return tuple(dict.fromkeys(tokens))


def _verify_name(
    raw_name: Any,
    haystack_folded: str,
    *,
    brand_tokens: tuple[str, ...] = (),
) -> str | None:
    if not isinstance(raw_name, str):
        return None
    name = _norm_ws(raw_name).strip(" .,;:|—–-")
    if not name or "@" in name or "://" in name or any(ch.isdigit() for ch in name):
        return None
    if len(name) < 3 or len(name) > 80:
        return None
    if not _contains_phrase(haystack_folded, name):
        return None
    check_name = _strip_honorific(name)
    if not _looks_like_person_name(check_name, brand_tokens=brand_tokens):
        return None
    return name


def _verify_quote(raw_quote: Any, haystack_folded: str) -> tuple[str | None, bool]:
    if raw_quote is None:
        return None, False
    if not isinstance(raw_quote, str):
        return None, True
    quote = _strip_outer_quotes(raw_quote)
    if not quote:
        return None, False
    if len(quote) < 4:
        return None, True
    if "[...]" in quote:
        parts = [p.strip() for p in quote.split("[...]") if p.strip()]
        if not parts or any(len(p) < 4 or not _contains_phrase(haystack_folded, p) for p in parts):
            return None, True
        return quote[:400], False
    if not _contains_phrase(haystack_folded, quote):
        return None, True
    return quote[:400], False


def _verify_email(raw_email: Any, raw_window: str, domain: str) -> tuple[str | None, bool]:
    if raw_email is None:
        return None, False
    if not isinstance(raw_email, str) or not raw_email.strip():
        return None, False
    email = _clean_email(raw_email)
    if not email or is_boilerplate_email(email) or is_generic_email(email):
        return None, True
    if not _contains_email_literal(raw_window, email):
        return None, True
    if domain and not work_email(email, domain, allow_inbox=False):
        return None, True
    return email, False


def _parse_positive_int(value: Any) -> tuple[int | None, bool]:
    """Return (int_or_None, invalid_flag)."""
    if value is None:
        return None, False
    if isinstance(value, bool):
        return None, True
    if isinstance(value, float):
        if not value.is_integer():
            return None, True
        num = int(value)
    elif isinstance(value, int):
        num = value
    elif isinstance(value, str):
        s = value.strip().replace(",", "").replace("\u00a0", "").replace(" ", "")
        if not s or not s.isdigit():
            return None, True
        num = int(s)
    else:
        return None, True
    if 1 <= num <= MAX_EMPLOYEES:
        return num, False
    return None, True


def _extract_grounded_number_spans(raw_text: str) -> list[tuple[int, int, int]]:
    """Extract (value, start, end) integer counts from raw_text (handling thousands & k/m)."""
    found: list[tuple[int, int, int]] = []
    for match in _NUMBER_TOKEN_RE.finditer(raw_text):
        num_str, suffix = match.group(1), (match.group(2) or "").lower()
        prefix = raw_text[max(0, match.start() - 25) : match.start()]
        after = raw_text[match.end() : match.end() + 25]
        if re.fullmatch(r"(?:19|20)\d{2}", num_str) and not suffix and _YEAR_PREFIX_RE.search(prefix):
            continue
        if _NON_HEADCOUNT_AFTER_RE.match(after) or re.search(r"[$€£₹]\s*$", prefix):
            continue
        if suffix in {"k", "m", "mn", "million"}:
            try:
                val = float(num_str.replace(",", "").replace("\u00a0", "").replace(" ", ""))
            except ValueError:
                continue
            mult = 1_000 if suffix == "k" else 1_000_000
            scaled = val * mult
            if scaled.is_integer():
                ival = int(scaled)
                if 1 <= ival <= MAX_EMPLOYEES:
                    found.append((ival, match.start(), match.end()))
            continue
        if "." in num_str:
            parts = num_str.split(".")
            if all(len(p) == 3 for p in parts[1:]) and len(parts[0]) >= 1:
                cleaned = "".join(parts)
            else:
                continue
        else:
            cleaned = num_str.replace(",", "").replace("\u00a0", "").replace(" ", "")
        if cleaned.isdigit():
            ival = int(cleaned)
            if 1 <= ival <= MAX_EMPLOYEES:
                found.append((ival, match.start(), match.end()))
    return found


def _ascii_fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _name_parts(name: str) -> list[str]:
    clean = _strip_honorific(name)
    return [_ascii_fold(tok) for tok in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]{1,}", clean)]


def _email_local_matches_name(email: str, name: str) -> bool:
    parts = _name_parts(name)
    if not parts:
        return False
    long_parts = {p for p in parts if len(p) >= 2}
    local_raw = _ascii_fold(email.split("@", 1)[0])
    local_parts = [p for p in re.split(r"[._+\-]", local_raw) if p]
    if any(len(lp) >= 2 and lp in long_parts for lp in local_parts):
        return True
    if len(parts) >= 2:
        first, last = parts[0], parts[-1]
        compact = re.sub(r"[._+\-]", "", local_raw)
        if compact in {first[0] + last, first + last[0], first + last, last + first}:
            return True
        if len(first) >= 3 and any(lp.startswith(first) for lp in local_parts):
            return True
        if len(last) >= 3 and any(last in lp for lp in local_parts):
            return True
    return False


def _email_belongs_to_other_person(
    email: str,
    owner_name: str,
    window_text: str,
    known_names: list[str],
    *,
    brand_tokens: tuple[str, ...] = (),
) -> bool:
    """Reject emails whose mailbox belongs to another person or mismatched first.last pattern."""
    if _email_local_matches_name(email, owner_name):
        return False
    owner_key = _strip_honorific(owner_name).casefold()
    other_names: list[str] = []
    seen: set[str] = {owner_key}
    for cand in known_names:
        ck = _strip_honorific(cand).casefold()
        if ck and ck not in seen:
            seen.add(ck)
            other_names.append(cand)
    for m in _NAME_SEQUENCE_RE.finditer(window_text):
        cand = _norm_ws(m.group(0))
        ck = _strip_honorific(cand).casefold()
        if ck and ck not in seen and _looks_like_person_name(cand, brand_tokens=brand_tokens):
            seen.add(ck)
            other_names.append(cand)
    for other in other_names:
        if _email_local_matches_name(email, other):
            return True
    # Dotted/separated personal mailboxes (first.last@) must match the attributed person.
    local_raw = _ascii_fold(email.split("@", 1)[0])
    local_parts = [p for p in re.split(r"[._+\-]", local_raw) if p]
    if (
        len(local_parts) >= 2
        and all(p.isalpha() and len(p) >= 2 for p in local_parts[:2])
        and not any(p in _GENERIC_MAILBOX_PARTS for p in local_parts)
    ):
        return True
    return False


def _resolve_duplicate_emails(
    entries: list[dict[str, Any]],
    window_text: str,
    window_folded: str,
    dropped: dict[str, int],
    *,
    brand_tokens: tuple[str, ...] = (),
) -> None:
    """Prevent cross-person email leaks for both multi-person duplicates and single-person swaps."""
    known_names = [e["name"] for e in entries if e.get("name")]
    for entry in entries:
        email = entry.get("email")
        if email and entry.get("name") and _email_belongs_to_other_person(
            email, entry["name"], window_text, known_names, brand_tokens=brand_tokens
        ):
            entry["email"] = None
            entry["email_status"] = "unknown"
            dropped["emails"] += 1

    by_email: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        if entry.get("email") and entry.get("name"):
            by_email[entry["email"]].append(entry)

    for email, owners in by_email.items():
        distinct_names = {_strip_honorific(o["name"]).casefold() for o in owners}
        if len(distinct_names) <= 1:
            continue
        token_matches = [o for o in owners if _email_local_matches_name(email, o["name"])]
        winner: dict[str, Any] | None = None
        if len({_strip_honorific(o["name"]).casefold() for o in token_matches}) == 1:
            winner = token_matches[0]
        else:
            email_pos = window_folded.find(email.casefold())
            if email_pos >= 0:
                distances = []
                for o in owners:
                    npos = window_folded.find(_fold(o["name"]))
                    if npos >= 0:
                        distances.append((abs(email_pos - npos), o))
                distances.sort(key=lambda pair: pair[0])
                if len(distances) == 1 or (
                    len(distances) >= 2 and distances[0][0] < distances[1][0]
                ):
                    winner = distances[0][1]
        winner_name = _strip_honorific(winner["name"]).casefold() if winner else None
        for o in owners:
            if winner_name is None or _strip_honorific(o["name"]).casefold() != winner_name:
                o["email"] = None
                o["email_status"] = "unknown"
                dropped["emails"] += 1


def _span_bound_flags(
    value: int,
    spans: list[tuple[int, int, int]],
    raw_text: str,
    quote: str | None,
) -> tuple[bool, bool, bool]:
    """Check floor/ceiling/strict-ceiling modifiers tightly adjacent to the number span."""
    raw_start = -1
    if quote:
        m_raw = re.search(re.escape(_norm_ws(raw_text)), _norm_ws(quote), re.I)
        if m_raw:
            raw_start = m_raw.start()
    norm_quote = _norm_ws(quote) if quote else ""

    for val, s, e in spans:
        if val != value:
            continue
        before = raw_text[max(0, s - 24) : s]
        after = raw_text[e : e + 12]
        if raw_start >= 0 and s < 24:
            q_pos = raw_start + s
            before = norm_quote[max(0, q_pos - 24) : q_pos]
        if raw_start >= 0 and e >= len(raw_text) - 2:
            q_end = raw_start + e
            after = norm_quote[q_end : q_end + 12]
        if _TIGHT_FLOOR_PREFIX_RE.search(before) or re.match(r"^\s*[km]?\s*\+", after, re.I):
            return True, False, False
        if _TIGHT_CEILING_PREFIX_RE.search(before):
            return False, True, bool(_TIGHT_STRICT_CEILING_PREFIX_RE.search(before))
    return False, False, False


def _verify_headcount_claims(
    raw_claims: Any,
    window_folded: str,
    *,
    source: str,
    source_url: str | None,
    dropped: dict[str, int],
) -> tuple[list[int], list[tuple[int, int]], list[dict[str, Any]]]:
    if not isinstance(raw_claims, list):
        return [], [], []
    exact_counts: set[int] = set()
    bands: set[tuple[int, int]] = set()
    verified: list[dict[str, Any]] = []
    seen_claims: set[tuple[int | None, int, int, str]] = set()

    for item in raw_claims[:MAX_HEADCOUNT_CLAIMS_PER_RESPONSE]:
        if not isinstance(item, dict):
            dropped["headcount"] += 1
            continue
        raw_text = _norm_ws(item.get("raw_text"))
        if not raw_text or not _contains_phrase(window_folded, raw_text):
            dropped["headcount"] += 1
            continue
        quote, quote_bad = _verify_quote(item.get("quote"), window_folded)
        if quote_bad:
            dropped["quotes"] += 1

        # Require the headcount cue in raw_text itself (never borrowed from elsewhere in quote).
        if not _HEADCOUNT_CUE_RE.search(raw_text):
            dropped["headcount"] += 1
            continue
        if _NON_HEADCOUNT_ONLY_RE.search(raw_text) and not _STRONG_HEADCOUNT_NOUN_RE.search(raw_text):
            dropped["headcount"] += 1
            continue

        lo, lo_bad = _parse_positive_int(item.get("min"))
        hi, hi_bad = _parse_positive_int(item.get("max"))
        if lo_bad or hi_bad or (lo is None and hi is None):
            dropped["headcount"] += 1
            continue
        if lo is not None and hi is not None and lo > hi:
            dropped["headcount"] += 1
            continue

        spans = _extract_grounded_number_spans(raw_text)
        grounded_nums = {val for val, _, _ in spans}
        if not grounded_nums:
            dropped["headcount"] += 1
            continue

        target_for_flags = lo if lo is not None else hi
        assert target_for_flags is not None
        quote_ctx = quote if (quote and _contains_phrase(_fold(quote), raw_text)) else None
        has_floor, has_ceiling, strict_ceiling = _span_bound_flags(target_for_flags, spans, raw_text, quote_ctx)
        if hi is not None and hi != target_for_flags and not has_floor and not has_ceiling:
            hi_floor, hi_ceiling, hi_strict = _span_bound_flags(hi, spans, raw_text, quote_ctx)
            has_floor = has_floor or hi_floor
            has_ceiling = has_ceiling or hi_ceiling
            strict_ceiling = strict_ceiling or hi_strict

        count: int | None = None
        out_min: int
        out_max: int

        def _ceil(val: int) -> int:
            return val - 1 if (strict_ceiling and val >= 2) else val

        if lo is not None and hi is not None and lo < hi:
            if hi == MAX_EMPLOYEES and has_floor and lo in grounded_nums:
                out_min, out_max = lo, MAX_EMPLOYEES
            elif lo == 1 and has_ceiling and hi in grounded_nums:
                out_min, out_max = 1, _ceil(hi)
            elif lo in grounded_nums and hi in grounded_nums:
                out_min, out_max = lo, hi
            else:
                dropped["headcount"] += 1
                continue
        elif lo is not None and hi is None:
            if lo not in grounded_nums or not has_floor:
                dropped["headcount"] += 1
                continue
            out_min, out_max = lo, MAX_EMPLOYEES
        elif lo is None and hi is not None:
            if hi not in grounded_nums or not has_ceiling:
                dropped["headcount"] += 1
                continue
            out_min, out_max = 1, _ceil(hi)
        else:
            assert lo is not None
            if lo not in grounded_nums:
                dropped["headcount"] += 1
                continue
            if has_floor and not has_ceiling:
                out_min, out_max = lo, MAX_EMPLOYEES
            elif has_ceiling and not has_floor:
                out_min, out_max = 1, _ceil(lo)
            else:
                count = lo
                out_min, out_max = lo, lo

        dedup_key = (count, out_min, out_max, raw_text.casefold()[:200])
        if dedup_key in seen_claims:
            continue
        seen_claims.add(dedup_key)
        if count is not None:
            exact_counts.add(count)
        else:
            bands.add((out_min, out_max))
        verified.append({
            "source": source,
            "source_url": source_url,
            "count": count,
            "min": out_min,
            "max": out_max,
            "raw_text": raw_text[:200],
            "status": "ok",
        })

    return sorted(exact_counts), sorted(bands), verified


def _dedupe_people(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in entries:
        key = (
            (entry.get("name") or "").casefold(),
            (entry.get("email") or "").casefold(),
            (entry.get("title") or "").casefold(),
        )
        prev = deduped.get(key)
        if prev is None:
            deduped[key] = entry
        elif not prev.get("evidence") and entry.get("evidence"):
            deduped[key] = entry
    return list(deduped.values())


def verify_extraction(
    parsed: dict[str, Any],
    window_text: str,
    *,
    kind: str = "jd",
    domain: str = "",
    company_name: str = "",
    source_url: str | None = None,
) -> dict[str, Any]:
    """Hard-ground every LLM output field against the exact window_text shown to the model."""
    result = _empty_result("ok")
    dropped = result["dropped"]
    window_folded = _fold(window_text)
    provider = "llm_jd" if kind == "jd" else "llm_site"
    brands = _brand_tokens(domain=domain, company_name=company_name)

    raw_people = parsed.get("people")
    people: list[dict[str, Any]] = []
    excluded_people: list[dict[str, Any]] = []
    all_entries: list[dict[str, Any]] = []

    if isinstance(raw_people, list):
        for item in raw_people[:MAX_PEOPLE_PER_RESPONSE]:
            if not isinstance(item, dict):
                dropped["names"] += 1
                continue
            name = _verify_name(item.get("name"), window_folded, brand_tokens=brands)
            quote, quote_bad = _verify_quote(item.get("quote"), window_folded)
            title = _norm_ws(item.get("title"))[:120]
            role_kind = _normalize_role_kind(item.get("role_kind"))
            title_cat = role_category(title)
            title_recruiter = bool(
                _JD_RECRUITER_RE.search(title) or _NORDIC_RECRUITER_RE.search(title)
            )
            quote_recruiter = bool(
                not title and quote and (
                    role_category(quote) in {"recruiter", "hr"}
                    or _JD_RECRUITER_RE.search(quote)
                    or _NORDIC_RECRUITER_RE.search(quote)
                )
            )
            is_hr_or_recruiter = (
                role_kind in {"recruiter", "hr"}
                or title_cat in {"recruiter", "hr"}
                or title_recruiter
                or quote_recruiter
            )

            if not name:
                dropped["names"] += 1
                if is_hr_or_recruiter:
                    email, email_bad = _verify_email(item.get("email"), window_text, domain)
                    if email_bad:
                        dropped["emails"] += 1
                    if email:
                        if quote_bad:
                            dropped["quotes"] += 1
                        if title_cat in {"recruiter", "hr"}:
                            q_role = title_cat
                        elif role_kind in {"recruiter", "hr"}:
                            q_role = role_kind
                        elif quote_recruiter and role_category(quote) in {"recruiter", "hr"}:
                            q_role = role_category(quote)
                        else:
                            q_role = "recruiter"
                        excluded_people.append({
                            "name": None,
                            "title": title,
                            "email": email,
                            "email_status": "unverified",
                            "linkedin_url": None,
                            "provider": provider,
                            "source_url": source_url,
                            "evidence": (quote or "")[:240] or None,
                            "department": None,
                            "role_kind": q_role,
                            "quote": quote,
                            "reporting_evidence": None,
                        })
                continue

            if quote_bad:
                dropped["quotes"] += 1
            reporting_ev, rep_bad = _verify_quote(item.get("reporting_evidence"), window_folded)
            if rep_bad:
                dropped["reporting_evidence"] += 1
            email, email_bad = _verify_email(item.get("email"), window_text, domain)
            if email_bad:
                dropped["emails"] += 1
            department, dept_bad = _normalize_department(item.get("department"))
            if dept_bad:
                dropped["department"] += 1

            # Require founder cue in a verified quote tied to this person (allowing
            # card-style quotes like "Co-Founder & CEO" immediately adjacent to the name).
            if role_kind == "founder" or title_cat == "founder":
                quote_folded = _fold(quote) if quote else ""
                cue_in_quote = bool(
                    quote_folded
                    and (_FOUNDER_RE.search(quote_folded) or re.search(r"\bfounded\s+by\b", quote_folded))
                )
                tied_to_name = bool(quote_folded and _contains_phrase(quote_folded, name))
                if cue_in_quote and not tied_to_name:
                    q_idx = window_folded.find(quote_folded)
                    n_folded = _fold(name)
                    if q_idx >= 0:
                        nearby = window_folded[max(0, q_idx - 80) : q_idx + len(quote_folded) + 40]
                        if _contains_phrase(nearby, n_folded):
                            # Reject if quote mentions a different person's name.
                            raw_q_slice = quote or ""
                            other_in_quote = any(
                                _strip_honorific(m.group(0)).casefold() != _strip_honorific(name).casefold()
                                and _looks_like_person_name(m.group(0), brand_tokens=brands)
                                for m in _NAME_SEQUENCE_RE.finditer(raw_q_slice)
                            )
                            tied_to_name = not other_in_quote
                has_founder_cue = cue_in_quote and tied_to_name
                if not has_founder_cue:
                    if title_cat == "founder":
                        title = ""
                        title_cat = "other"
                    role_kind = "other"

            excluded = False
            if role_kind in {"recruiter", "hr"} or title_cat in {"recruiter", "hr"} or title_recruiter:
                if title_cat in {"recruiter", "hr"}:
                    role_kind = title_cat
                elif role_kind not in {"recruiter", "hr"}:
                    role_kind = "recruiter"
                excluded = True
            elif quote_recruiter:
                q_cat = role_category(quote)
                role_kind = q_cat if q_cat in {"recruiter", "hr"} else "recruiter"
                excluded = True
            elif title and (_EXCLUDED_ROLE_RE.search(title) or _ASSISTANT_OR_FO_RE.search(title)):
                role_kind = "other"
                excluded = True
            elif title_cat == "dept_head" and role_kind == "other":
                role_kind = "dept_lead"
            elif title_cat in {"founder", "hiring_manager", "exec"} and role_kind == "other":
                role_kind = title_cat

            entry = {
                "name": name,
                "title": title,
                "email": email,
                "email_status": "unverified" if email else "unknown",
                "linkedin_url": None,
                "provider": provider,
                "source_url": source_url,
                "evidence": (quote or reporting_ev or "")[:240] or None,
                "department": department,
                "role_kind": role_kind,
                "quote": quote,
                "reporting_evidence": reporting_ev,
            }
            all_entries.append(entry)
            if excluded:
                excluded_people.append(entry)
            else:
                people.append(entry)

    _resolve_duplicate_emails(all_entries, window_text, window_folded, dropped, brand_tokens=brands)

    # If a person/email was flagged as recruiter/HR/excluded, block it from target people.
    excluded_emails = {p["email"] for p in excluded_people if p.get("email")}
    excluded_names = {_strip_honorific(p["name"]).casefold() for p in excluded_people if p.get("name")}
    filtered_people = []
    for p in people:
        if (
            (p.get("email") and p["email"] in excluded_emails)
            or _strip_honorific(p["name"]).casefold() in excluded_names
        ):
            excluded_people.append(p)
        else:
            filtered_people.append(p)

    exact_counts, bands, claims = _verify_headcount_claims(
        parsed.get("headcount_claims"),
        window_folded,
        source=provider,
        source_url=source_url,
        dropped=dropped,
    )
    dept_hint, hint_bad = _normalize_department(parsed.get("department_hint"))
    if hint_bad:
        dropped["department"] += 1

    result["people"] = _dedupe_people(filtered_people)
    result["excluded_people"] = _dedupe_people(excluded_people)
    result["headcount_claims"] = exact_counts
    result["size_bands"] = bands
    result["claims"] = claims
    result["department_hint"] = dept_hint
    return result


class _GoogleClient:
    """Google's OpenAI-compatible endpoint, isolated from Groq credentials."""

    def __init__(self, key, timeout):
        self.key = key
        self.timeout = timeout
        self.chat = SimpleNamespace(completions=self)

    def create(self, **kwargs):
        r = requests.post(
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            json=kwargs, headers={"Authorization": "Bearer " + self.key},
            allow_redirects=False, timeout=self.timeout,
        )
        if r.status_code != 200:
            error = requests.HTTPError(response=r)
            error.status_code = r.status_code
            raise error
        return json.loads(r.text, object_hook=lambda fields: SimpleNamespace(**fields))


class _RequestPacer:
    """Space request starts across models and shared extractor views."""

    def __init__(self, interval: float, tpm: int = 8000):
        self.interval = interval
        self.tpm = max(1000, int(tpm))
        self.next_start = 0.0
        self._last_start = 0.0
        self.lock = threading.Lock()

    def wait(self, estimated_tokens=0):
        with self.lock:
            now = time.monotonic()
            delay = self.next_start - now
            if delay > 0:
                time.sleep(delay)
                now = time.monotonic()
            self._last_start = now
            self.next_start = now + max(self.interval, 60 * estimated_tokens / self.tpm)

    def record_usage(self, actual_tokens: int) -> None:
        if not actual_tokens or actual_tokens <= 0:
            return
        with self.lock:
            self.next_start = self._last_start + max(self.interval, 60 * actual_tokens / self.tpm)


def _resolve_models(models: Any, env: Mapping[str, str]) -> tuple[str, ...]:
    if models:
        resolved = tuple(str(m).strip() for m in models if str(m).strip())
        if resolved:
            return resolved
    raw_env = str(env.get("LLM_EXTRACT_MODELS") or "").strip()
    if raw_env:
        resolved = tuple(m.strip() for m in raw_env.split(",") if m.strip())
        if resolved:
            return resolved
    return DEFAULT_MODELS


def _retry_after_seconds(exc: Exception, default: float) -> float:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers and hasattr(headers, "get"):
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw is not None:
            try:
                value = float(str(raw).strip())
            except ValueError:
                return default
            if 0 < value <= 600:
                return value
    return default


class GroqExtractor:
    """Budgeted, cached Groq extractor with hard grounding."""

    def __init__(
        self,
        *,
        clients: list[Any] | None = None,
        models: tuple[str, ...] | list[str] = DEFAULT_MODELS,
        budget: LLMBudget | None = None,
        cache: MutableMapping[str, dict[str, Any]] | None = None,
        max_chars: int = DEFAULT_MAX_CHARS,
        timeout: float = DEFAULT_TIMEOUT,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        enabled: bool | None = None,
        _lock: threading.Lock | None = None,
        _pacer: _RequestPacer | None = None,
        _google_pacer: _RequestPacer | None = None,
        _cooldown: dict[tuple[int, str], float] | None = None,
    ):
        self._pacer = _pacer
        self._google_pacer = _google_pacer
        self.clients = list(clients) if clients is not None else []
        self.models = tuple(models) if models else DEFAULT_MODELS
        self.cooldown: dict[tuple[int, str], float] = _cooldown if _cooldown is not None else {}
        self._lock = _lock if _lock is not None else threading.Lock()
        self.budget = budget if budget is not None else LLMBudget(DEFAULT_MAX_CALLS)
        self.cache: MutableMapping[str, dict[str, Any]] = cache if cache is not None else {}
        self.max_chars = max(200, int(max_chars))
        self.timeout = timeout
        self.max_tokens = int(max_tokens)
        self.cooldown_seconds = float(cooldown_seconds)
        self.enabled = (len(self.clients) > 0) if enabled is None else bool(enabled and self.clients)
        self.status_counts: dict[str, int] = defaultdict(int)

    def _record_status(self, kind: str, model: str, status: str) -> None:
        with self._lock:
            self.status_counts[f"{kind}:{model or 'none'}:{status}"] += 1

    def _complete(
        self, prompt: str, *, _kind: str = "jd", _used_model: list[str] | None = None
    ) -> tuple[str | None, int, str, str | None]:
        """Try active (model, client) pairs respecting cooldowns and budget."""
        calls_made = 0
        saw_rate_limit = False
        saw_error = False
        last_reason: str | None = None
        google_fallback_allowed = False
        has_gemma = any(m.startswith("gemma-") for m in self.models)

        with self._lock:
            has_clients = bool(self.clients)
        if not has_clients:
            self._record_status(_kind, "none", "disabled")
            return None, 0, "disabled", "no_api_keys"

        for model in self.models:
            is_google_model = model.startswith(("gemini-", "gemma-"))
            with self._lock:
                snapshot = list(self.clients)
            for client in snapshot:
                if isinstance(client, _GoogleClient) != is_google_model:
                    continue
                if (
                    isinstance(client, _GoogleClient)
                    and model == GOOGLE_FALLBACK_MODEL
                    and has_gemma
                    and not google_fallback_allowed
                ):
                    continue
                pair = (id(client), model)
                with self._lock:
                    if client not in self.clients:
                        continue
                    cd = self.cooldown.get(pair, 0)
                    if time.monotonic() < cd:
                        saw_rate_limit = True
                        if model.startswith("gemma-") and cd != float("inf"):
                            google_fallback_allowed = True
                        continue
                if not self.budget.consume(1):
                    self._record_status(_kind, model, "budget_exhausted")
                    return None, calls_made, "budget_exhausted", "budget_exhausted"
                calls_made += 1
                try:
                    kwargs: dict[str, Any] = {
                        "model": model,
                        "messages": [
                            {"role": "system", "content": _SYSTEM_PROMPT},
                            {"role": "user", "content": prompt},
                        ],
                        "temperature": 0,
                        "max_tokens": self.max_tokens,
                        "response_format": {"type": "json_object"},
                    }
                    if model.startswith("qwen/") or model.startswith("gemma-"):
                        kwargs["reasoning_effort"] = "none"
                    elif model.startswith("openai/gpt-oss-"):
                        kwargs["reasoning_effort"] = "low"
                    pacer = self._google_pacer if isinstance(client, _GoogleClient) else self._pacer
                    if pacer:
                        # Conservative pre-call estimate without full max_tokens output reservation.
                        estimate = len((_SYSTEM_PROMPT + prompt).encode()) // 4 + 250
                        pacer.wait(estimate)
                    response = client.chat.completions.create(**kwargs)
                    usage = getattr(response, "usage", None)
                    total_tokens = getattr(usage, "total_tokens", None) if usage is not None else None
                    if pacer and isinstance(total_tokens, int) and total_tokens > 0:
                        pacer.record_usage(total_tokens)
                    choices = getattr(response, "choices", None) or ()
                    if not choices:
                        saw_error = True
                        last_reason = "empty_response"
                        self._record_status(_kind, model, "empty")
                        continue
                    choice = choices[0]
                    if getattr(choice, "finish_reason", None) != "stop":
                        saw_error = True
                        last_reason = "truncated"
                        self._record_status(_kind, model, "truncated")
                        break
                    content = getattr(getattr(choice, "message", None), "content", None)
                    if content and str(content).strip():
                        if _used_model is not None:
                            _used_model.append(model)
                        return str(content).strip(), calls_made, "ok", None
                    saw_error = True
                    last_reason = "empty_response"
                    self._record_status(_kind, model, "empty")
                except Exception as exc:
                    status = getattr(exc, "status_code", None)
                    if status in (401, 403):
                        with self._lock:
                            self.cooldown[pair] = float("inf")
                            applicable = [
                                m for m in self.models
                                if m.startswith(("gemini-", "gemma-")) == isinstance(client, _GoogleClient)
                            ]
                            if (
                                client in self.clients
                                and applicable
                                and all(self.cooldown.get((id(client), m), 0) == float("inf") for m in applicable)
                            ):
                                self.clients.remove(client)
                        saw_error = True
                        last_reason = "auth_failed"
                        self._record_status(_kind, model, "auth_failed")
                    elif status in (413, 422):
                        self._record_status(_kind, model, "http_4xx")
                        return None, calls_made, "error", "payload_too_large"
                    elif status == 400:
                        saw_error = True
                        last_reason = "bad_request"
                        self._record_status(_kind, model, "http_4xx")
                        break
                    elif status == 404:
                        with self._lock:
                            self.cooldown[pair] = float("inf")
                        self.budget.refund(1)
                        saw_error = True
                        last_reason = "model_not_found"
                        self._record_status(_kind, model, "http_404")
                    elif status == 429:
                        wait = _retry_after_seconds(exc, self.cooldown_seconds)
                        with self._lock:
                            self.cooldown[pair] = time.monotonic() + wait
                        if model.startswith("gemma-"):
                            google_fallback_allowed = True
                        self.budget.refund(1)
                        saw_rate_limit = True
                        last_reason = "rate_limited"
                        self._record_status(_kind, model, "rate_limited")
                    else:
                        if model.startswith("gemma-") and (
                            status == 503 or isinstance(exc, (requests.Timeout, TimeoutError))
                        ):
                            google_fallback_allowed = True
                        # Only cool down non-Gemma or transient errors so non-transient 500s stay explicit.
                        if not model.startswith("gemma-") or status == 503 or isinstance(exc, (requests.Timeout, TimeoutError)):
                            with self._lock:
                                self.cooldown[pair] = time.monotonic() + self.cooldown_seconds
                        saw_error = True
                        last_reason = type(exc).__name__
                        self._record_status(_kind, model, "error")

        with self._lock:
            remaining_clients = bool(self.clients)
        if not remaining_clients and last_reason == "auth_failed":
            return None, calls_made, "error", "auth_failed"
        if saw_rate_limit and calls_made == 0:
            self._record_status(_kind, "none", "rate_limited")
            return None, calls_made, "rate_limited", "rate_limited"
        if saw_rate_limit and not saw_error:
            return None, calls_made, "rate_limited", "rate_limited"
        if saw_rate_limit and last_reason == "rate_limited":
            return None, calls_made, "rate_limited", "rate_limited"
        return None, calls_made, "error", last_reason or "provider_unavailable"

    def extract(
        self,
        text: str,
        *,
        kind: str = "jd",
        domain: str = "",
        company_name: str = "",
        job_title: str = "",
        source_url: str | None = None,
    ) -> dict[str, Any]:
        """Extract grounded contacts/headcount/department from raw JD or site text."""
        norm_kind = "site" if str(kind or "").strip().lower() == "site" else "jd"
        window_text = select_extraction_window(text, max_chars=self.max_chars)
        if not window_text:
            self._record_status(norm_kind, "none", "empty")
            return _empty_result("empty", reason="empty_text")

        key = _cache_key(window_text, kind=norm_kind, domain=domain, job_title=job_title)
        with self._lock:
            if key in self.cache:
                cached = copy.deepcopy(self.cache[key])
                cached["status"] = "cached"
                cached["calls_made"] = 0
                cached["reason"] = "cache_hit"
                self.status_counts[f"{norm_kind}:cache:cached"] += 1
                return cached
            active = self.enabled and bool(self.clients)

        if not active:
            self._record_status(norm_kind, "none", "disabled")
            return _empty_result("disabled", reason="no_api_keys")
        if not self.budget.can_call():
            self._record_status(norm_kind, "none", "budget_exhausted")
            return _empty_result("budget_exhausted", reason="budget_exhausted")

        prompt = _build_prompt(
            window_text,
            kind=norm_kind,
            domain=domain,
            company_name=company_name,
            job_title=job_title,
        )
        used_model: list[str] = []
        raw_reply, calls_made, call_status, call_reason = self._complete(
            prompt, _kind=norm_kind, _used_model=used_model
        )
        if raw_reply is None:
            return _empty_result(call_status, calls_made=calls_made, reason=call_reason)

        model_name = used_model[0] if used_model else "unknown"
        parsed = parse_llm_json(raw_reply)
        if parsed is None:
            self._record_status(norm_kind, model_name, "invalid_json")
            return _empty_result("error", calls_made=calls_made, reason="invalid_json")

        verified = verify_extraction(
            parsed,
            window_text,
            kind=norm_kind,
            domain=domain,
            company_name=company_name,
            source_url=source_url,
        )
        verified["calls_made"] = calls_made
        verified["status"] = "ok"
        verified["reason"] = None
        self._record_status(norm_kind, model_name, "ok")
        # Only cache successfully parsed responses so transient errors can retry next run.
        with self._lock:
            self.cache[key] = copy.deepcopy(verified)
        return verified


def build_extractor(
    env: Mapping[str, str] | None = None,
    max_calls: int = DEFAULT_MAX_CALLS,
    *,
    models: tuple[str, ...] | list[str] | None = None,
    cache: MutableMapping[str, dict[str, Any]] | None = None,
    client: Any = None,
    clients: list[Any] | None = None,
    budget: LLMBudget | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    timeout: float = DEFAULT_TIMEOUT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
) -> GroqExtractor:
    """Create a GroqExtractor from env vars (or injected client(s)); offline if no keys."""
    effective_env: Mapping[str, str] = os.environ if env is None else env
    resolved_models = _resolve_models(models, effective_env)
    resolved_budget = budget
    if resolved_budget is None:
        raw_cap = str(effective_env.get("LLM_EXTRACT_MAX_CALLS") or "").strip()
        if raw_cap.isdigit():
            resolved_budget = LLMBudget(int(raw_cap))
        else:
            resolved_budget = LLMBudget(max_calls)

    pacer = None
    google_pacer = None
    resolved_clients: list[Any] = []
    if clients is not None:
        resolved_clients = [c for c in clients if c is not None]
    elif client is not None:
        resolved_clients = [client]
    else:
        key = (effective_env.get("API_KEY1") or "").strip()
        if key:
            from groq import Groq

            resolved_clients = [Groq(api_key=key, timeout=timeout, max_retries=0)]
            pacer = _RequestPacer(interval=7.0, tpm=8000)
        google_key = (effective_env.get("GEMINI_API_KEY") or "").strip()
        if google_key:
            resolved_clients.append(_GoogleClient(google_key, timeout))
            primary = (effective_env.get("GEMINI_MODEL") or GOOGLE_PRIMARY_MODEL).strip()
            google_models = [primary]
            if primary.startswith("gemma-") and primary != GOOGLE_FALLBACK_MODEL:
                google_models.append(GOOGLE_FALLBACK_MODEL)
            resolved_models = tuple(dict.fromkeys((*resolved_models, *google_models)))
            google_pacer = _RequestPacer(interval=7.0, tpm=250_000)

    return GroqExtractor(
        clients=resolved_clients,
        _pacer=pacer,
        _google_pacer=google_pacer,
        models=resolved_models,
        budget=resolved_budget,
        cache=cache,
        max_chars=max_chars,
        timeout=timeout,
        max_tokens=max_tokens,
        cooldown_seconds=cooldown_seconds,
        enabled=bool(resolved_clients),
    )


def extract_with_llm(
    text: str,
    *,
    kind: str = "jd",
    domain: str = "",
    company_name: str = "",
    job_title: str = "",
    source_url: str | None = None,
    client: Any = None,
    cache: MutableMapping[str, dict[str, Any]] | None = None,
    budget: LLMBudget | None = None,
    models: tuple[str, ...] | list[str] | None = None,
    env: Mapping[str, str] | None = None,
    max_chars: int | None = None,
) -> dict[str, Any]:
    """Single-call convenience wrapper returning grounded extraction results."""
    if isinstance(client, GroqExtractor):
        if cache is None and budget is None and models is None and max_chars is None:
            extractor = client
        else:
            # Never mutate the caller's shared extractor; share live clients/cooldown/lock.
            extractor = GroqExtractor(
                clients=client.clients,
                models=tuple(models) if models is not None else client.models,
                budget=budget if budget is not None else client.budget,
                cache=cache if cache is not None else client.cache,
                max_chars=max_chars if max_chars is not None else client.max_chars,
                timeout=client.timeout,
                max_tokens=client.max_tokens,
                cooldown_seconds=client.cooldown_seconds,
                enabled=client.enabled,
                _lock=client._lock,
                _pacer=client._pacer,
                _google_pacer=client._google_pacer,
                _cooldown=client.cooldown,
            )
            extractor.clients = client.clients
    else:
        extractor = build_extractor(
            env=env,
            models=models,
            cache=cache,
            client=client,
            budget=budget,
            max_chars=DEFAULT_MAX_CHARS if max_chars is None else max_chars,
        )
    return extractor.extract(
        text,
        kind=kind,
        domain=domain,
        company_name=company_name,
        job_title=job_title,
        source_url=source_url,
    )
