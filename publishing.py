"""Shared Level 5 delivery logic for regular and sustainability jobs."""

import json
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup
from groq import Groq
from langdetect import DetectorFactory, LangDetectException, detect
from httpx import TransportError
from postgrest.exceptions import APIError

DetectorFactory.seed = 0
TARGET = "jobs_uploadable_wp"
MODELS = ("openai/gpt-oss-120b", "qwen/qwen3.8-27b")


class Enrichment:
    def __init__(self):
        keys = [os.getenv(f"API_KEY{i}", "").strip() for i in range(1, 7)]
        self.clients = [
            Groq(api_key=k, timeout=30, max_retries=0) for k in dict.fromkeys(keys) if k
        ]
        self.cooldown = {}
        self.fallbacks = 0
        if not self.clients:
            print(
                "::warning::No Groq credentials configured. Holding jobs until credentials are available."
            )

    def complete(self, prompt, system=None, max_tokens=300, temperature=0, track_description=False):
        # Location lookups share this client. Keep description telemetry separate.
        messages = [{"role": "user", "content": prompt}]
        if system:
            messages.insert(0, {"role": "system", "content": system})
        for model in MODELS:
            for client in self.clients.copy():
                pair = (client, model)
                if time.monotonic() < self.cooldown.get(pair, 0):
                    continue
                try:
                    kwargs = {
                        "model": model,
                        "messages": messages,
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                    }
                    if model.startswith("qwen/"):
                        kwargs["reasoning_effort"] = "none"
                    response = client.chat.completions.create(**kwargs)
                    choice = response.choices[0]
                    if track_description:
                        self.model = model
                        self.finish = choice.finish_reason
                    if choice.finish_reason != "stop":
                        # Other keys would return the same truncated completion.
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
                    elif status in (400, 413, 422):
                        return None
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
                self.reason = "invalid_structure" if self.model else "provider_unavailable"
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


def description_issue(text, source_words=0):
    if not text or not text.startswith("ROLE\n- "):
        return "structure"
    if re.search(r"##|<[^>]+>|cookie policy|privacy policy|equal opportunity employer|company description|about (us|the company)", text, re.I):
        return "boilerplate"
    bullets = [line[2:].strip() for line in text.splitlines() if line.startswith("- ")]
    if not bullets or len(bullets[0].split()) < 3 or any(
        re.search(r"(?:\b(?:and|or|to|for|with|of|the|in|a|an|including|by|from)|\.{3}|…|[:,])$", line, re.I)
        for line in bullets
    ):
        return "unfinished"
    body = " ".join(bullets)
    if len(body.split()) < max(60, min(150, source_words // 8)):
        return "thin"
    if not english(body) or not english(body[-600:]):
        return "language"
    return None


def plain_word_count(text):
    if not text:
        return 0
    soup = BeautifulSoup(str(text), "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    return len(soup.get_text(" ", strip=True).split())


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


def insert_jobs(db, rows, stats):
    # Retrying an ambiguous write must never reset a synced job or replace its slug.
    try:
        inserted = execute(
            db.table(TARGET).upsert(
                rows, on_conflict="job_id,source_table", ignore_duplicates=True
            )
        )
        stats["inserted"] += len(inserted)
        stats["already_present"] += len(rows) - len(inserted)
    except Exception as exc:
        if not str(getattr(exc, "code", "")).startswith(("22", "23")):
            raise
        if len(rows) == 1:
            print(f"::error::Database rejected job {rows[0]['job_id']} ({exc.code})")
            stats["rejected"] += 1
            return
        middle = len(rows) // 2
        insert_jobs(db, rows[:middle], stats)
        insert_jobs(db, rows[middle:], stats)


def publish(db, source, selection, enrichment, build_row, batch_size=50):
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=90)).isoformat()
    # Each workflow owns retention for its own source.
    execute(
        db.table(TARGET).delete().eq("source_table", source).lt("published_at", cutoff)
    )
    stats = Counter(inserted=0, rejected=0)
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
        for row in page:
            if row["id"] in seen:
                stats["already_present"] += 1
            elif plain_word_count(row.get("original_description")) < 60:
                stats["short"] += 1
            elif not english(BeautifulSoup(row["original_description"], "html.parser").get_text(" ", strip=True)):
                stats["non_english"] += 1
            else:
                obj = build_row(row)
                if obj is None:
                    stats["location_filtered"] += 1
                else:
                    issue = description_issue(obj["generated_description"], plain_word_count(row["original_description"]))
                    if not obj["generated_description"]:
                        issue = getattr(enrichment, "reason", "empty")
                    print(json.dumps(dict(source=source, job=row["id"], model=getattr(enrichment, "model", None),
                                          finish=getattr(enrichment, "finish", None), outcome=issue or "accepted",
                                          input_words=plain_word_count(row["original_description"]),
                                          output_words=plain_word_count(obj["generated_description"]),
                                          department=obj.get("department"))))
                    if issue:
                        stats["held_" + issue] += 1
                    else:
                        rows.append(obj)
        for start in range(0, len(rows), 10):
            insert_jobs(db, rows[start : start + 10], stats)
        print(f"{source} through ID {cursor}: {dict(stats)}")
    accepted = stats["inserted"]
    held = sum(n for reason, n in stats.items() if reason.startswith("held_"))
    print(json.dumps(dict(event="job_quality", source=source, accepted=accepted, held=held,
                          accepted_pct=round(100 * accepted / (accepted + held), 1) if accepted + held else None,
                          counts=dict(stats))))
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


def enforce_structural_rules(text):
    if not text:
        return ""

    sections = {"ROLE": [], "REQUIREMENTS": [], "BENEFITS": []}
    current_section = None

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue

        heading = line.upper().rstrip(":")

        if heading in ("ROLE", "RESPONSIBILITIES"):
            current_section = "ROLE"
            continue

        if heading in ("REQUIREMENTS", "QUALIFICATIONS"):
            current_section = "REQUIREMENTS"
            continue

        if heading in ("BENEFITS", "PERKS"):
            current_section = "BENEFITS"
            continue

        if current_section and line.startswith("-"):
            if not PLACEHOLDER_BULLET_RE.match(line):
                sections[current_section].append(line)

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
- Do not include company introductions, marketing fluff, culture statements, About company stuff or legal disclaimers.
- Output only plain text (no commentary or emoticons)

Input job posting:
<<<{text}>>>
"""
    raw_response = enrichment.complete(
        prompt,
        system="You are a strict job description cleaner. You never explain, infer, or add content.",
        track_description=True,
        max_tokens=2200,
        temperature=0.2,
    )
    if not raw_response:
        return ""

    return enforce_structural_rules(raw_response)
