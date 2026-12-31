"""Run python daily_publications.py from this repo with gh authenticated.

Count confirmed Supabase inserts by publisher run start date (IST). Includes
manual runs, failed runs with summaries, and reruns. Does not measure WP sync.
"""

import io
import json
import re
import subprocess
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
WORKFLOWS = {"level5.yml": "jobs", "level5_sustain.yml": "jobs_sustain"}


def api(path):
    return subprocess.check_output(["gh", "api", "repos/{owner}/{repo}/actions/" + path])


def inserted(log, source, success, metric="inserted"):
    # Page counters are cumulative. Older runs have no job_quality event.
    for line in reversed(log.splitlines()):
        if '{"event": "job_quality"' in line:
            event = json.loads(line[line.index('{"event": "job_quality"'):])
            if event["source"] == source:
                return event["counts"].get(metric)
        if success and metric == "inserted":
            match = re.search(rf"\b{source} through ID \d+: .*?'inserted': (\d+)", line)
            if match:
                return int(match[1])
    return None


def read_attempt(item):
    day, source, path, success = item
    try:
        with zipfile.ZipFile(io.BytesIO(api(path))) as archive:
            log = "\n".join(archive.read(n).decode("utf-8-sig", errors="replace")
                            for n in archive.namelist() if "/" not in n)
        return day, source, inserted(log, source, success), inserted(log, source, success, "confirmed_listed")
    except (subprocess.CalledProcessError, zipfile.BadZipFile):
        return day, source, None, None


def attempts(start):
    for workflow, source in WORKFLOWS.items():
        page = 1
        while True:
            path = (f"workflows/{workflow}/runs?branch=main&per_page=100&page={page}"
                    f"&created=%3E%3D{start - timedelta(days=1)}")
            runs = json.loads(api(path))["workflow_runs"]
            for run in runs:
                for attempt in range(1, run["run_attempt"] + 1):
                    base = f"runs/{run['id']}/attempts/{attempt}"
                    info = run if attempt == run["run_attempt"] else json.loads(api(base))
                    stamp = info["run_started_at"] or info["created_at"]
                    day = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(IST).date()
                    if day >= start:
                        yield day, source, base + "/logs", info["conclusion"] == "success"
            if len(runs) < 100:
                break
            page += 1


def main():
    today = datetime.now(IST).date()
    start = today - timedelta(days=7)
    counts = {start + timedelta(days=i): Counter() for i in range(8)}
    with ThreadPoolExecutor(4) as pool:
        for day, source, value, listed in pool.map(read_attempt, attempts(start)):
            if listed is None:
                counts[day]["no_evidence"] += 1
            else:
                counts[day]["listed"] += listed
            if value is None:
                counts[day]["unknown"] += 1
            else:
                counts[day][source] += value
    print("Date (IST)  Regular  Sustain  Total  Confirmed listed  Target 10 listed")
    for day, row in counts.items():
        total = row["jobs"] + row["jobs_sustain"]
        listed = row["listed"]
        result = "met" if listed >= 10 else "below"
        if row["no_evidence"]:
            result = "incomplete evidence"
            listed = "?"
        if row["unknown"] or not all(source in row for source in WORKFLOWS.values()):
            result = "incomplete logs"
        print(f"{day}  {row['jobs']:7}  {row['jobs_sustain']:7}  {total:5}  {listed!s:>16}  {result}")


if __name__ == "__main__":
    main()
