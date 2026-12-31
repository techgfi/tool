"""Shared Level 5 delivery logic for regular and sustainability jobs."""

import json
import os
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup
from groq import Groq
from langdetect import DetectorFactory, LangDetectException, detect
from httpx import TransportError
from postgrest.exceptions import APIError

from job_quality import experience_patch, interleave, requisition, listing_status
from scraper_utils import vehicle_finance_title
from location_utils import CITY_STATE_MAP, clean_location, standardize_location_offline

DetectorFactory.seed = 0
TARGET = "jobs_uploadable_wp"
MODELS = ("openai/gpt-oss-120b", "qwen/qwen3.8-27b")


class Enrichment:
    def __init__(self):
        key = os.getenv("API_KEY1", "").strip()
        self.clients = [Groq(api_key=key, timeout=30, max_retries=0)] if key else []
        self.cooldown = {}
        self.rate_limited = set()
        self.wait_budget = 600.0
        self.fallbacks = 0
        self.department_meta = {}
        if not self.clients:
            print(
                "::warning::No Groq credentials configured. Holding jobs until credentials are available."
            )

    def complete(self, prompt, system=None, max_tokens=300, temperature=0, track_description=False):
        # Location lookups share this client. Keep description telemetry separate.
        messages = [{"role": "user", "content": prompt}]
        if system:
            messages.insert(0, {"role": "system", "content": system})
        result = self._try_models(messages, max_tokens, temperature, track_description)
        # Both publishers share quota. Only block for descriptions, and only
        # when every remaining model is cooling down. Never wait on bad input.
        if result or not track_description:
            return result
        now = time.monotonic()
        pairs = [(c, m) for c in self.clients for m in MODELS]
        if any(self.cooldown.get(pair, 0) <= now for pair in pairs):
            return None
        retry_at = min((self.cooldown[p] for p in pairs if p in self.rate_limited),
                       default=float("inf"))
        delay = retry_at - now
        if delay > min(90, self.wait_budget):
            return None
        self.wait_budget -= delay
        print(f"Rate limited. Retrying description in {delay:.1f}s.")
        time.sleep(delay)
        return self._try_models(messages, max_tokens, temperature, track_description)

    def _try_models(self, messages, max_tokens, temperature, track_description):
        for model in MODELS:
            for client in self.clients.copy():
                pair = (client, model)
                if time.monotonic() < self.cooldown.get(pair, 0):
                    continue
                self.rate_limited.discard(pair)
                try:
                    kwargs = {
                        "model": model,
                        "messages": messages,
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                    }
                    if model.startswith("qwen/"):
                        kwargs["reasoning_effort"] = "none"
                    elif model.startswith("openai/gpt-oss-"):
                        kwargs["reasoning_effort"] = "low"
                    response = client.chat.completions.create(**kwargs)
                    choice = response.choices[0]
                    if track_description:
                        self.model = model
                        self.finish = choice.finish_reason
                    if choice.finish_reason != "stop":
                        break
                    content = choice.message.content
                    if content and content.strip():
                        return content.strip()
                except Exception as exc:
                    status = getattr(exc, "status_code", None)
                    # Never log the provider's message or any part of a credential.
                    print(
                        f"::warning::Groq {model} failed ({status or type(exc).__name__})"
                    )
                    if status == 401:
                        self.clients.remove(client)
                        print("::warning::Check API_KEY1 (unauthorized)")
                    elif status == 429:
                        headers = getattr(getattr(exc, "response", None), "headers", {})
                        try:
                            seconds = max(1.0, float(headers.get("retry-after", 60)))
                        except (TypeError, ValueError):
                            seconds = 60
                        self.cooldown[pair] = time.monotonic() + seconds
                        self.rate_limited.add(pair)
                    elif status in (413, 422):
                        return None
                    elif status == 400:
                        # Parameter or format rejection may be model-specific; try the next model.
                        break
                    elif status == 404:
                        # Retired/missing model: skip it for the rest of the run.
                        self.cooldown[pair] = float("inf")
                    else:
                        self.cooldown[pair] = time.monotonic() + 60
        return None

    def description(self, text):
        self.model = self.finish = None
        self.reason = "provider_unavailable"
        for _ in range(2):
            result = clean_description(self, text)
            if not result:
                if self.model:
                    self.reason = "truncated" if self.finish == "length" else "invalid_structure"
                else:
                    self.reason = "provider_unavailable"
                if not self.model:
                    break
                continue
            self.reason = description_issue(result, plain_word_count(text))
            if not self.reason:
                return result
        self.fallbacks += 1
        return ""


def english(text):
    try:
        return detect(text) == "en"
    except LangDetectException:
        return False


def _tail_at_word_boundary(text, size=600):
    if len(text) <= size:
        return text
    tail = text[-size:]
    if not text[-size - 1].isspace():
        parts = tail.split(None, 1)
        if len(parts) == 2:
            tail = parts[1]
    return tail.strip()


def _role_bullets(text):
    role = []
    in_role = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped in ("ROLE", "REQUIREMENTS", "BENEFITS"):
            in_role = stripped == "ROLE"
            continue
        if in_role and stripped.startswith("- "):
            role.append(stripped[2:].strip())
    return role


_HTML_TAG_RE = r"</?[a-z][a-z0-9]*(?:\s[^<>]*?)?/?>"
_BOILERPLATE_RE = re.compile(
    rf"##|{_HTML_TAG_RE}|cookie policy|privacy policy|equal opportunity employer|company description|\babout (?:us|the company)\b",
    re.I,
)
_UNFINISHED_BULLET_RE = re.compile(
    r"(?:\b(?:and|or|to|for|with|of|the|in|a|an|including|by|from)|\.{3}|…|[:,;(\[–—])$",
    re.I,
)


def description_issue(text, source_words=0):
    if not text or not text.startswith("ROLE\n- "):
        return "structure"
    if _BOILERPLATE_RE.search(text):
        return "boilerplate"
    bullets = [line[2:].strip() for line in text.splitlines() if line.startswith("- ")]
    role_bullets = _role_bullets(text)
    if (
        not bullets
        or not role_bullets
        or any(len(line.split()) < 3 for line in role_bullets)
        or any(_UNFINISHED_BULLET_RE.search(line) for line in bullets)
    ):
        return "unfinished"
    body = " ".join(bullets)
    if len(body.split()) < max(60, min(150, source_words // 8)):
        return "thin"
    if not english(body):
        return "language"
    if len(body) > 600 and not english(_tail_at_word_boundary(body, 600)):
        return "language"
    return None


def plain_text(text):
    if not text:
        return ""
    soup = BeautifulSoup(str(text), "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    return soup.get_text(" ", strip=True)


def plain_word_count(text):
    return len(plain_text(text).split())


_TRACKING_QUERY_PARAMS = frozenset({
    "ref", "gh_src", "source", "lever-source", "fbclid", "gclid", "mc_cid", "mc_eid",
})
_NON_COMPANY_HOST_SUFFIXES = (
    "linkedin.com", "google.com", "forms.gle", "linktr.ee", "facebook.com",
    "instagram.com", "twitter.com", "x.com", "youtube.com", "github.com",
    "medium.com", "notion.so", "notion.site", "wellfound.com", "angel.co",
    "ycombinator.com", "crunchbase.com", "glassdoor.com", "indeed.com",
    "naukri.com", "greenhouse.io", "lever.co", "myworkdayjobs.com",
    "myworkdaysite.com", "darwinbox.in", "darwinbox.com", "keka.com",
    "smartrecruiters.com", "zohorecruit.com", "zohorecruit.in", "freshteam.com",
    "workable.com", "bamboohr.com", "ashbyhq.com", "breezy.hr", "oraclecloud.com",
    "taleo.net", "eightfold.ai", "workday.com", "rippling.com", "pinpointhq.com",
    "comeet.com", "pyjamahr.com", "klimb.io", "peoplehr.net", "adp.com",
    "successfactors.com", "successfactors.eu",
)
_LEGAL_SUFFIX_RE = re.compile(
    r"(?:\b(?:private\s+limited|pvt\.?\s*ltd\.?|pvt\.?|limited|ltd\.?|incorporated|inc\.?|llc|llp|corporation|corp\.?))+\s*$",
    re.I,
)
_GENERIC_COMPANY_NAMES = frozenset({"", "unknown", "na", "n/a", "none", "null"})
_GENERIC_COMPANY_ALIASES = frozenset({
    "india", "usa", "global", "remote", "apac", "emea", "intl", "international",
    "group", "tech", "technology", "technologies", "solutions", "services", "labs",
    "pvt", "ltd", "inc", "llc", "llp", "corp", "limited", "private", "foundation",
    "trust", "holdings", "ventures", "capital", "energy", "solar", "climate",
    "green", "sustainability", "consulting", "partners", "careers", "jobs",
    "asia", "europe", "africa", "americas", "latam", "saas", "esg", "ehs", "hse",
    "b2b", "b2c",
})


def normalize_published_at(value, today=None):
    """Validate ISO date/timestamp and clamp future dates to UTC today."""
    if today is None:
        today = datetime.now(timezone.utc).date()
    if value is None or not str(value).strip():
        raise ValueError("Missing published_at")
    parsed = date.fromisoformat(str(value).strip()[:10])
    if parsed > today:
        return today.isoformat(), True
    return parsed.isoformat(), False


def canonical_job_url(url):
    if not url or not str(url).strip().startswith(("http://", "https://")):
        return ""
    try:
        parsed = urlparse(str(url).strip())
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if not host:
            return ""
        path = parsed.path.rstrip("/") or "/"
        params = [
            (k.lower(), v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_QUERY_PARAMS
        ]
        params.sort()
        return urlunparse(("https", host, path, "", urlencode(params), ""))
    except Exception:
        return ""


def company_domain(url):
    if not url:
        return ""
    raw = str(url).strip()
    if not raw or "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    if not raw.lower().startswith(("http://", "https://")):
        return ""
    try:
        host = (urlparse(raw).hostname or "").lower().rstrip(".").removeprefix("www.")
    except Exception:
        return ""
    if not host or "." not in host or host.startswith(".") or ".." in host:
        return ""
    if any(host == s or host.endswith("." + s) for s in _NON_COMPANY_HOST_SUFFIXES):
        return ""
    return host


def _norm_words(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def company_aliases(name):
    if not name:
        return set()
    raw = str(name).strip()
    if raw.lower() in _GENERIC_COMPANY_NAMES:
        return set()
    aliases = set()
    parens = re.findall(r"\(([^)]*)\)", raw)
    base_raw = re.sub(r"\([^)]*\)", " ", raw)
    for candidate in (raw, base_raw):
        stripped = _LEGAL_SUFFIX_RE.sub("", candidate).strip(" ,.-")
        norm = _norm_words(stripped)
        if len(norm) >= 2 and norm not in _GENERIC_COMPANY_NAMES and norm not in _GENERIC_COMPANY_ALIASES:
            aliases.add(norm)
    for group in parens:
        compact = re.sub(r"[^a-z0-9]+", "", group.lower())
        if compact in _GENERIC_COMPANY_ALIASES or compact in _GENERIC_COMPANY_NAMES:
            continue
        if len(compact) >= 3 or (len(compact) >= 2 and any(ch.isdigit() for ch in compact)):
            aliases.add(compact)
    return aliases


def normalize_title(title):
    if not title:
        return ""
    return _norm_words(title)


_HYPHEN_REMOTE_RE = re.compile(r"^(remote|wfh)\s*-\s*(.+)$|^(.+?)\s*-\s*(remote|wfh)$", re.I)


def normalize_dedup_location(location):
    if not location:
        return ""
    cleaned = clean_location(location)
    if not cleaned:
        return ""
    _, allow_india_expand = standardize_location_offline(cleaned)
    raw_parts = []
    for part in re.split(r"[,;/|]", cleaned):
        part = part.strip()
        if not part:
            continue
        match = _HYPHEN_REMOTE_RE.match(part)
        if match:
            raw_parts.extend(g.strip() for g in match.groups() if g and g.strip())
        else:
            raw_parts.append(part)
    tokens = set()
    for part in raw_parts:
        norm = _norm_words(part)
        if not norm:
            continue
        if norm in ("remote", "wfh", "work from home"):
            tokens.add("remote")
        elif allow_india_expand and norm in CITY_STATE_MAP:
            city, state = CITY_STATE_MAP[norm]
            tokens.add(_norm_words(city))
            tokens.add(_norm_words(state))
            tokens.add("india")
        else:
            tokens.add(norm)
    return "|".join(sorted(tokens))


def dedup_keys(row):
    keys = set()
    url = canonical_job_url(row.get("job_url"))
    if url:
        keys.add(("url", url))
    identity = requisition(row.get("job_url"))
    if identity:
        keys.add(identity)
    title = normalize_title(row.get("title"))
    if title:
        loc = normalize_dedup_location(row.get("location"))
        for alias in company_aliases(row.get("company_name")):
            keys.add(("ctl", alias, title, loc))
        dom = company_domain(row.get("company_website"))
        if dom:
            keys.add(("dtl", dom, title, loc))
    return keys


def load_dedup_index(db, cutoff, page_size=1000):
    seen = set()
    offset = 0
    while True:
        page = execute(
            db.table(TARGET)
            .select("source_table,job_id,company_name,company_website,title,location,job_url")
            .gte("published_at", cutoff)
            .order("source_table")
            .order("job_id")
            .range(offset, offset + page_size - 1)
        )
        for item in page:
            seen.update(dedup_keys(item))
        if len(page) < page_size:
            break
        offset += len(page)
    return seen


def execute(query):
    for attempt in range(5):
        try:
            response = query.execute()
            if response is None or response.data is None:
                raise RuntimeError("Missing Supabase response")
            return response.data
        except (APIError, TransportError) as exc:
            code = str(getattr(exc, "code", ""))
            if code.startswith(("22", "23", "42", "PGRST")) or attempt == 4:
                raise
            time.sleep(2**attempt)


def insert_jobs(db, rows, stats, listed_ids=()):
    # Retrying an ambiguous write must never reset a synced job or replace its slug.
    try:
        inserted = execute(
            db.table(TARGET).upsert(
                rows, on_conflict="job_id,source_table", ignore_duplicates=True
            )
        )
        stats["inserted"] += len(inserted)
        stats["confirmed_listed"] += sum(item.get("job_id") in listed_ids for item in inserted)
        stats["already_present"] += len(rows) - len(inserted)
        return set()
    except Exception as exc:
        if not str(getattr(exc, "code", "")).startswith(("22", "23")):
            raise
        if len(rows) == 1:
            print(f"::error::Database rejected job {rows[0]['job_id']} ({exc.code})")
            stats["rejected"] += 1
            return {rows[0]["job_id"]}
        middle = len(rows) // 2
        rejected = insert_jobs(db, rows[:middle], stats, listed_ids)
        rejected.update(insert_jobs(db, rows[middle:], stats, listed_ids))
        return rejected


MAX_TENANT_CHECK_FAILURES = 2


def _check_listing(url, identity, check_budget, tenant_failures):
    tenant = identity[:2]
    if check_budget <= 0 or tenant_failures[tenant] >= MAX_TENANT_CHECK_FAILURES:
        return "unknown", check_budget
    started = time.monotonic()
    status = listing_status(url)
    elapsed = time.monotonic() - started
    if status == "unknown":
        tenant_failures[tenant] += 1
        if tenant_failures[tenant] >= MAX_TENANT_CHECK_FAILURES:
            print(
                f"::warning::Skipping further listing checks for {tenant[0]}:{tenant[1]} "
                "after repeated unknown/error responses"
            )
    else:
        tenant_failures[tenant] = 0
    return status, check_budget - elapsed


def publish(
    db,
    source,
    selection,
    enrichment,
    build_row,
    batch_size=50,
    extract_meta=None,
    standardize_meta=None,
):
    today = datetime.now(timezone.utc).date()
    cutoff = (today - timedelta(days=90)).isoformat()
    # Each workflow owns retention for its own source.
    execute(
        db.table(TARGET).delete().eq("source_table", source).lt("published_at", cutoff)
    )
    dedup_seen = load_dedup_index(db, cutoff)
    stats = Counter(inserted=0, rejected=0, confirmed_listed=0)
    dept_counts = Counter()
    check_budget = 120.0  # shared across all pages, so an ATS outage cannot consume the run
    tenant_failures = Counter()
    cursor = None
    while True:
        query = (
            db.table(source)
            .select(selection)
            .eq("is_active", True)
            .gte("published_date", cutoff)
            .order("id", desc=True)
            .limit(batch_size)
        )
        if cursor is not None:
            query = query.lt("id", cursor)
        page = execute(query)
        if not page:
            break
        cursor = page[-1]["id"]
        existing = execute(
            db.table(TARGET)
            .select("job_id")
            .eq("source_table", source)
            .in_("job_id", [row["id"] for row in page])
        )
        seen = {item["job_id"] for item in existing}
        rows = []
        pending_keys = []
        listed_ids = set()
        batch_dedup = set()
        ordered = interleave(page, extract_meta) if extract_meta else page
        for row in ordered:
            if row["id"] in seen:
                stats["already_present"] += 1
                continue
            if source == "jobs_sustain" and vehicle_finance_title(row.get("title")):
                stats["irrelevant"] += 1
                continue
            url_key = canonical_job_url(row.get("job_url"))
            if url_key and ("url", url_key) in dedup_seen:
                stats["duplicate"] += 1
                print(json.dumps(dict(source=source, job=row["id"], outcome="duplicate", match="url")))
                continue
            source_text = plain_text(row.get("original_description"))
            source_words = len(source_text.split())
            if source_words < 60:
                stats["short"] += 1
                continue
            if not english(source_text):
                stats["non_english"] += 1
                continue
            if extract_meta is not None:
                meta = extract_meta(row)
                if dedup_keys(meta) & (dedup_seen | batch_dedup):
                    stats["duplicate"] += 1
                    print(json.dumps(dict(source=source, job=row["id"], outcome="duplicate", match="meta")))
                    continue
            identity = requisition(row.get("job_url"))
            status = "unknown"
            if identity and identity[0] == "zoho":
                status, check_budget = _check_listing(
                    row["job_url"], identity, check_budget, tenant_failures
                )
            if status == "closed":
                stats["closed"] += 1
                continue
            if standardize_meta is not None:
                std_meta = standardize_meta(row)
                if std_meta is None:
                    stats["location_filtered"] += 1
                    continue
                if dedup_keys(std_meta) & (dedup_seen | batch_dedup):
                    stats["duplicate"] += 1
                    print(
                        json.dumps(
                            dict(
                                source=source,
                                job=row["id"],
                                outcome="duplicate",
                                match="meta_std",
                            )
                        )
                    )
                    continue
            if hasattr(enrichment, "department_meta"):
                enrichment.department_meta = {}
            obj = build_row(row)
            if obj is None:
                stats["location_filtered"] += 1
                continue
            issue = description_issue(obj["generated_description"], source_words)
            if not obj["generated_description"]:
                issue = getattr(enrichment, "reason", "empty")
            if not issue and obj.get("published_at") is not None:
                raw_pub = obj["published_at"]
                try:
                    norm_pub, clamped = normalize_published_at(raw_pub, today=today)
                    obj["published_at"] = norm_pub
                    if clamped:
                        stats["clamped_future_date"] += 1
                        print(f"::warning::Clamped future published_at for {source} job {row['id']}: {raw_pub} -> {norm_pub}")
                except ValueError:
                    issue = "invalid_date"
            keys = set()
            if not issue:
                keys = dedup_keys(obj)
                if keys & (dedup_seen | batch_dedup):
                    stats["duplicate"] += 1
                    dept_meta = getattr(enrichment, "department_meta", None) or {}
                    print(json.dumps(dict(source=source, job=row["id"], model=getattr(enrichment, "model", None),
                                          finish=getattr(enrichment, "finish", None), outcome="duplicate",
                                          input_words=source_words,
                                          output_words=plain_word_count(obj["generated_description"]),
                                          department=obj.get("department"), **dept_meta)))
                    continue
            dept_meta = getattr(enrichment, "department_meta", None) or {}
            print(json.dumps(dict(source=source, job=row["id"], model=getattr(enrichment, "model", None),
                                  finish=getattr(enrichment, "finish", None), outcome=issue or "accepted",
                                  input_words=source_words,
                                  output_words=plain_word_count(obj["generated_description"]),
                                  department=obj.get("department"), **dept_meta)))
            if issue:
                stats["held_" + issue] += 1
            else:
                if obj.get("department"):
                    dept_counts[obj["department"]] += 1
                if identity and identity[0] == "smart":
                    status, check_budget = _check_listing(
                        row["job_url"], identity, check_budget, tenant_failures
                    )
                if status == "listed":
                    listed_ids.add(obj["job_id"])
                obj.update(experience_patch(obj, row.get("original_description")))
                rows.append(obj)
                pending_keys.append((obj["job_id"], keys))
                batch_dedup.update(keys)
        for start in range(0, len(rows), 10):
            chunk = rows[start : start + 10]
            rejected_ids = insert_jobs(db, chunk, stats, listed_ids) or set()
            for jid, keys in pending_keys[start : start + 10]:
                if jid not in rejected_ids:
                    dedup_seen.update(keys)
        print(f"{source} through ID {cursor}: {dict(stats)}")
    accepted = stats["inserted"]
    held = sum(n for reason, n in stats.items() if reason.startswith("held_"))
    print(json.dumps(dict(event="job_quality", source=source, accepted=accepted, held=held,
                          accepted_pct=round(100 * accepted / (accepted + held), 1) if accepted + held else None,
                          counts=dict(stats), departments=dict(dept_counts))))
    if enrichment.fallbacks:
        print(
            f"::warning::{enrichment.fallbacks} descriptions held for retry. Check model results and quota."
        )
    if stats["held_provider_unavailable"] and not stats["inserted"]:
        raise RuntimeError("No working description provider")
    if stats["rejected"]:
        raise RuntimeError(f"{stats['rejected']} jobs could not be published")
    return stats


PLACEHOLDER_BULLET_RE = re.compile(
    r"^(?:-\s*)?(?:"
    r"none(?:\s+(?:mentioned|provided|listed|specified|offered|available))?|"
    r"n/?a|not\s+(?:mentioned|provided|listed|specified|applicable|available|stated)|"
    r"no\s+(?:specific|particular|additional)\s+(?:benefits|perks|requirements|information|details)(?:\s+(?:mentioned|provided|listed|specified|offered|available))?|"
    r"no\s+(?:information|benefits|perks|requirements|data)(?:\s+(?:mentioned|provided|listed|specified|offered|available|included))?"
    r")\s*\.?$",
    re.IGNORECASE,
)


_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_BULLET_PREFIX_RE = re.compile(r"^[-*•]\s*")


def enforce_structural_rules(text):
    if not text:
        return ""

    sections = {"ROLE": [], "REQUIREMENTS": [], "BENEFITS": []}
    current_section = None

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue

        heading = re.sub(r"^[#*\s]+|[#*\s:]+$", "", line).upper()

        if heading in ("ROLE", "RESPONSIBILITIES", "KEY RESPONSIBILITIES"):
            current_section = "ROLE"
            continue

        if heading in ("REQUIREMENTS", "QUALIFICATIONS", "MINIMUM QUALIFICATIONS", "PREFERRED QUALIFICATIONS"):
            current_section = "REQUIREMENTS"
            continue

        if heading in ("BENEFITS", "PERKS", "BENEFITS & PERKS", "PERKS & BENEFITS"):
            current_section = "BENEFITS"
            continue

        if current_section and _BULLET_PREFIX_RE.match(line):
            item = _BULLET_PREFIX_RE.sub("", line).strip()
            item = _BOLD_RE.sub(r"\1", item).strip()
            if not item or re.fullmatch(r"[-*•\s]+", item):
                continue
            normalized = "- " + item
            if not PLACEHOLDER_BULLET_RE.match(normalized):
                sections[current_section].append(normalized)

    # ROLE must always exist
    if not sections["ROLE"]:
        return ""

    output = []
    output.append("ROLE")
    output.extend(sections["ROLE"])

    # REQUIREMENTS only if real bullets exist
    if sections["REQUIREMENTS"]:
        output.append("")
        output.append("REQUIREMENTS")
        output.extend(sections["REQUIREMENTS"])

    # BENEFITS only if real bullets exist
    if sections["BENEFITS"]:
        output.append("")
        output.append("BENEFITS")
        output.extend(sections["BENEFITS"])

    return "\n".join(output)


def clean_description(enrichment, text):
    if plain_word_count(text) < 60:
        return ""

    prompt = f"""
You are a job description cleaner and formatter.

Task:
Extract and structure the job description into these three sections:

ROLE
- List all the key tasks and responsibilities using bullets that begin with '-'.

REQUIREMENTS
- List all skills, experience, and qualifications needed using bullets with '-'.

BENEFITS
- List benefits or perks offered using bullets with '-'.

Formatting rules:
- Use the headings exactly as: ROLE, REQUIREMENTS, BENEFITS
- In case the job description doesn't list any benefits or perks, have only 2 headings- ROLE and REQUIREMENTS. In such cases don't have a separate section for BENEFITS.
- Leave a blank line between each section.
- Do not include company introductions, marketing fluff, culture statements, About company stuff, cookie/privacy/EEO notices, or legal disclaimers.
- Retain all substantive responsibilities, requirements, and benefits without truncating or over-summarizing.
- Write complete bullets in English only; do not leave fragment bullets (at least 3 words per ROLE bullet) or end any bullet with a preposition, comma, colon, or ellipsis.
- Output only plain text (no markdown headings like #, no **bold**, no HTML, no commentary or emoticons).

Input job posting:
<<<{text}>>>
"""
    raw_response = enrichment.complete(
        prompt,
        system="You are a strict job description cleaner. You never explain, infer, or add content.",
        track_description=True,
        max_tokens=4096,
        temperature=0.2,
    )
    if not raw_response:
        return ""

    return enforce_structural_rules(raw_response)
