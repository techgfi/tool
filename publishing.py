"""Shared Level 5 delivery logic for regular and sustainability jobs."""

import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import escape

from bs4 import BeautifulSoup
from groq import Groq
from httpx import TransportError
from postgrest.exceptions import APIError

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
                "::warning::No Groq credentials configured. Using source descriptions."
            )

    def complete(self, prompt, system=None, max_tokens=300, temperature=0):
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
                    content = response.choices[0].message.content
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
        result = clean_description(self, text)
        if result:
            return result
        self.fallbacks += 1
        return source_description(text)


def plain_word_count(text):
    if not text:
        return 0
    soup = BeautifulSoup(str(text), "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    return len(soup.get_text(" ", strip=True).split())


def source_description(text):
    """Keep employer wording and paragraph boundaries when generation fails."""
    soup = BeautifulSoup(text, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    for tag in soup.find_all(["p", "div", "br", "li", "h1", "h2", "h3", "h4"]):
        tag.insert_before("\n")
        tag.insert_after("\n")
    plain = soup.get_text(" ")
    if len(plain.split()) <= 50:
        return ""
    sections = {"ROLE": [], "REQUIREMENTS": [], "BENEFITS": []}
    headings = {
        "job description": "ROLE",
        "role": "ROLE",
        "responsibilities": "ROLE",
        "key responsibilities": "ROLE",
        "requirements": "REQUIREMENTS",
        "qualifications": "REQUIREMENTS",
        "skills": "REQUIREMENTS",
        "benefits": "BENEFITS",
        "perks": "BENEFITS",
    }
    section = "ROLE"
    for line in re.split(r"\n|\s+\|\s+|•", plain):
        line = " ".join(line.split()).lstrip("-* ")
        if not line:
            continue
        heading = line.lower().rstrip(":")
        if heading in headings:
            section = headings[heading]
        else:
            safe = escape(line, quote=False).replace("[", "&#91;")
            sections[section].append("- " + safe)
    if not sections["ROLE"]:
        return ""
    return "\n\n".join(
        key + "\n" + "\n".join(lines) for key, lines in sections.items() if lines
    )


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
            elif plain_word_count(row.get("original_description")) <= 50:
                stats["short"] += 1
            else:
                obj = build_row(row)
                if obj is None:
                    stats["location_filtered"] += 1
                elif not obj["generated_description"]:
                    stats["rejected"] += 1
                    print(f"::error::No usable description for job {row['id']}")
                else:
                    rows.append(obj)
        for start in range(0, len(rows), 10):
            insert_jobs(db, rows[start : start + 10], stats)
        print(f"{source} through ID {cursor}: {dict(stats)}")
    if enrichment.fallbacks:
        print(
            f"::warning::{enrichment.fallbacks} descriptions needed local formatting. Check Groq credentials and quota."
        )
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
    if plain_word_count(text) <= 50:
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
        max_tokens=1000,
        temperature=0.2,
    )
    if not raw_response:
        return ""

    return enforce_structural_rules(raw_response)
