"""Incremental collection from public employer feeds, without a browser."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import re
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from level4.pipeline import insert_new_jobs
from level4.public_feeds import BoardReader, FEEDS, read_board
from location_utils import offline_india_check
from scraper_utils import (
    apply_poll_holds, record_sustain_scrapes,
    USER_AGENT, create_supabase_from_env, fetch_all_rows, fetch_sustain_companies,
    filter_boards_to_poll, load_existing_urls, retry_call, upsert_jobs_batched,
)


def select_openings(boards, today, backlog_per_board=6):
    """Keep all fresh roles, then fill older inventory gradually per employer."""
    recent = (today - timedelta(days=7)).isoformat()
    seen = set()
    batches = []
    for jobs in boards:
        selected = []
        backlog = 0
        for job in sorted(jobs, key=lambda x: (x["published_date"] >= recent,
                                              offline_india_check(x["location"]) is True,
                                              x["published_date"]), reverse=True):
            if job["job_url"] in seen:
                continue
            if job["published_date"] < recent:
                if backlog >= backlog_per_board:
                    continue
                backlog += 1
            seen.add(job["job_url"])
            selected.append(job)
        # Publisher scans descending job IDs.
        batches.append(selected[::-1])
    return batches


def targets(db):
    main = fetch_all_rows(lambda: db.table("ats_website").select(
        "id,ats_url,ats_name,poll_frequency,companies(name,status)").order("id"))
    main = apply_poll_holds(db, main, "jobs")
    boards = []
    for sustain, rows in [(False, main), (True, fetch_sustain_companies(db))]:
        for row in filter_boards_to_poll(rows):
            ats = (row.get("ats_detected" if sustain else "ats_name") or "").lower().replace("success factors", "successfactors")
            if ats not in FEEDS or (sustain and ats == "workday"):
                continue
            company = row.get("companies") or {}
            if company.get("status") in ("disabled", "duplicate"):
                continue
            url = row.get("jobs_page_url" if sustain else "ats_url") or ""
            if not re.fullmatch(FEEDS[ats][0], urlsplit(url).netloc.lower()):
                continue
            boards.append(dict(id=row["id"], ats=ats, url=url, sustain=sustain,
                               company=row.get("company_name") if sustain else company.get("name")))
    return boards


def collect(board, known):
    with requests.Session() as session:
        session.headers["User-Agent"] = USER_AGENT
        client = BoardReader(session)
        try:
            jobs = read_board(board, client, known)
            return jobs, ("partial" if client.failed or client.deferred else "ok")
        except Exception as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            return [], f"http_{code}" if code else type(exc).__name__


def run(db, preview=False, sustain_only=False):
    boards = targets(db)
    if sustain_only:
        boards = [board for board in boards if board["sustain"]]
    if not boards:
        print("No public feeds due")
        return
    known = load_existing_urls(db, "jobs") | load_existing_urls(db, "jobs_sustain")
    now = datetime.now(timezone.utc)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda b: collect(b, known), boards))
    batches = select_openings([r[0] for r in results], now.date())
    failed = errors = 0
    main, sustain, logs = [], [], []
    for board, (found, status), batch in zip(boards, results, batches):
        ok = status in ("ok", "partial")
        errors += not ok
        print(json.dumps(dict(company=board["company"], ats=board["ats"], status=status,
                              eligible=len(found), selected=len(batch), board=board["id"])))
        if board["sustain"]:
            sustain.extend(dict(job, company_sustain_id=board["id"]) for job in batch)
        else:
            sid = str(uuid4())
            stamp = now.isoformat()
            logs.append(dict(id=sid, ats_website_id=board["id"], created_at=stamp, updated_at=stamp,
                             finished_at=datetime.now(timezone.utc).isoformat(),
                             status=("success" if found else "empty") if status == "ok" else "failed"))
            main.extend(dict(job, scrape_id=sid, created_at=stamp, updated_at=stamp) for job in batch)
    print(f"Public feeds: boards={len(boards)} failures={errors} main={len(main)} sustain={len(sustain)} preview={preview}")
    if preview:
        if errors == len(boards):
            raise RuntimeError("All public feeds failed")
        return
    record_sustain_scrapes(db, [
        dict(company_sustain_id=b["id"], url=b["url"], company=b["company"],
             status=("success" if jobs else "empty") if status == "ok" else "failed",
             started_at=now.isoformat(), finished_at=datetime.now(timezone.utc).isoformat())
        for b, (jobs, status) in zip(boards, results) if b["sustain"]
    ], label="Public feeds")
    if logs:
        retry_call(lambda: db.table("scrapes").upsert(logs).execute())
    if errors == len(boards):
        raise RuntimeError("All public feeds failed")
    if main:
        failed += insert_new_jobs(db, sorted(main, key=lambda j: j["published_date"]))
    if sustain:
        _, write_errors = upsert_jobs_batched(db, "jobs_sustain", sustain, ignore_duplicates=True)
        failed += write_errors
    if failed:
        raise RuntimeError(f"{failed} public feed jobs rejected")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--sustain-only", action="store_true")
    args = parser.parse_args()
    run(create_supabase_from_env(), args.preview, args.sustain_only)
