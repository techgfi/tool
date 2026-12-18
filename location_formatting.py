"""Backfill empty/NULL locations in jobs_uploadable_wp from each row's source_table."""

from collections import defaultdict
import os

from dotenv import load_dotenv

from location_utils import standardize_location
from publishing import Enrichment, execute
from scraper_utils import create_supabase_from_env

load_dotenv()

TARGET_TABLE = "jobs_uploadable_wp"
BATCH_SIZE = 200
ALLOWED_SOURCES = {"jobs", "jobs_sustain"}


def fetch_missing_locations(supabase, limit=None):
    rows = []
    offset = 0
    while True:
        page_size = BATCH_SIZE if limit is None else min(BATCH_SIZE, limit - len(rows))
        if page_size <= 0:
            break
        batch = execute(
            supabase.table(TARGET_TABLE)
            .select("job_id, source_table")
            .or_("location.is.null,location.eq.")
            .order("source_table")
            .order("job_id")
            .range(offset, offset + page_size - 1)
        )
        rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += len(batch)
    return rows


def fetch_raw_locations_by_source(supabase, target_rows):
    ids_by_source = defaultdict(list)
    for row in target_rows:
        source = row.get("source_table")
        if source in ALLOWED_SOURCES:
            ids_by_source[source].append(row["job_id"])

    raw_by_key = {}
    for source, ids in ids_by_source.items():
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            data = execute(supabase.table(source).select("id, location").in_("id", chunk))
            for item in data:
                raw_by_key[(source, item["id"])] = item.get("location")
    return raw_by_key


def run():
    limit_env = (os.getenv("LOCATION_LIMIT") or "100").strip().lower()
    limit = None if limit_env in ("0", "all", "none") else int(limit_env)
    supabase = create_supabase_from_env()
    enrichment = Enrichment()
    cache = {}

    target_rows = fetch_missing_locations(supabase, limit=limit)
    if not target_rows:
        print("No rows with empty/NULL location.")
        return

    raw_by_key = fetch_raw_locations_by_source(supabase, target_rows)
    grouped_ids = defaultdict(list)
    skipped = 0
    for row in target_rows:
        source = row.get("source_table")
        if source not in ALLOWED_SOURCES:
            print(f"::warning::Skipping row {row.get('job_id')} with unknown source_table={source!r}")
            skipped += 1
            continue
        job_id = row["job_id"]
        std_loc = standardize_location(
            raw_by_key.get((source, job_id)),
            llm_complete=enrichment.complete,
            cache=cache,
            fallback_to_title=False,
        )
        if not std_loc:
            skipped += 1
            continue
        grouped_ids[(source, std_loc)].append(job_id)

    updated = 0
    for (source, std_loc), ids in grouped_ids.items():
        for i in range(0, len(ids), BATCH_SIZE):
            chunk = ids[i : i + BATCH_SIZE]
            res = execute(
                supabase.table(TARGET_TABLE)
                .update({"location": std_loc, "is_synced": False})
                .eq("source_table", source)
                .in_("job_id", chunk)
            )
            updated += len(res)

    print(f"Updated {updated} rows; skipped {skipped} unresolved/invalid rows.")


if __name__ == "__main__":
    run()
