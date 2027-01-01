"""Read-only by default. Review already-synced listings without republishing them."""

import argparse
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from job_quality import experience_patch, listing_status, requisition, security_role
from publishing import TARGET, canonical_job_url, description_issue, execute
from scraper_utils import create_supabase_from_env, vehicle_finance_title

REVIEWS = "publication_reviews"


def closure_action(row, prior, status, now):
    if status not in ("closed", "gone"):
        return "reset" if prior else None
    if prior and prior["job_url"] == row["job_url"]:
        age = now - datetime.fromisoformat(prior["checked_at"].replace("Z", "+00:00"))
        if timedelta(0) <= age < timedelta(hours=12):
            return None
        if timedelta(hours=12) <= age <= timedelta(hours=72):
            return "closed"
    return "suspect"


def clean_legacy(text):
    # Only the known four-section fallback format. Never manufacture requirements.
    parts = re.split(
        r"(?m)^- ### (Company Description|Job Description|Qualifications|Additional Info)\s*$",
        text,
    )
    if parts[1::2] != [
        "Company Description",
        "Job Description",
        "Qualifications",
        "Additional Info",
    ]:
        return None
    # Additional Info may include compensation, benefits or application instructions.
    # Keep these for manual review rather than silently losing them.
    if re.search(
        r"benefit|salary|compensation|insurance|apply|leave|pension|pay range|bonus|deadline",
        parts[8],
        re.IGNORECASE,
    ):
        return None
    role, req = parts[4].strip(), parts[6].strip()
    if not role.startswith("- ") or not req.startswith("- "):
        return None
    extra = parts[8].strip()
    if extra:
        # Preserve substantive extra details instead of discarding them.
        req += "\n" + extra
    result = f"ROLE\n{role}\n\nREQUIREMENTS\n{req}"
    if not description_issue(result, len(text.split())):
        return result
    return None


def repair(row, raw):
    patch = experience_patch(row, raw)
    if (
        security_role(row.get("title"), row.get("department"))
        and row.get("department") == "Operations & Supply Chain"
    ):
        patch["department"] = "IT & Systems"
    text = row.get("generated_description") or ""
    if "### Company Description" in text:
        cleaned = clean_legacy(text)
        if cleaned:
            patch["generated_description"] = cleaned
    return patch


def pages(db, table, key, size=100, action=None, tie_breaker=None):
    cursor = 0
    tb_cursor = None
    while True:
        query = db.table(table).select("*")
        if action:
            query = query.eq("action", action)
        if tie_breaker and tb_cursor is not None:
            if isinstance(cursor, int) and re.fullmatch(r"[a-z_]+", str(tb_cursor)):
                query = query.or_(
                    f"{key}.gt.{cursor},and({key}.eq.{cursor},{tie_breaker}.gt.{tb_cursor})"
                )
            else:
                query = query.gt(key, cursor)
        else:
            query = query.gt(key, cursor)
        query = query.order(key)
        if tie_breaker:
            query = query.order(tie_breaker)
        rows = execute(query.limit(size))
        if not rows:
            break
        yield rows
        if len(rows) < size:
            break
        cursor = rows[-1][key]
        if tie_breaker:
            tb_cursor = rows[-1].get(tie_breaker)


def run(
    db,
    apply=False,
    repairs=False,
    check_links=True,
    max_check_seconds=2400,
    max_tenant_unknowns=5,
    experience_only=False,
):
    if experience_only:
        repairs, check_links = True, False
    now = datetime.now(timezone.utc)
    started = time.monotonic()
    stats = Counter()
    tenant_unknowns = Counter()
    prior = {}
    repaired = set()
    recorded_actions = set()
    for page in pages(db, REVIEWS, "publication_id", action="suspect"):
        for event in page:
            prior[event["publication_id"]] = event
    if repairs:
        for page in pages(db, REVIEWS, "publication_id", action="repair"):
            repaired.update(event["publication_id"] for event in page)
    for act in ("closed", "duplicate", "irrelevant"):
        for page in pages(db, REVIEWS, "publication_id", action=act):
            recorded_actions.update((act, event["publication_id"]) for event in page)
    originals = set()
    for page in pages(db, TARGET, "id"):
        raw = {}
        if repairs:
            for table in ("jobs", "jobs_sustain"):
                ids = [
                    r["job_id"]
                    for r in page
                    if r["source_table"] == table
                    and r.get("min_ex") is None
                    and r.get("max_ex") is None
                    and not r.get("experience_range")
                ]
                if ids:
                    for source in execute(
                        db.table(table).select("id,original_description").in_("id", ids)
                    ):
                        raw[table, source["id"]] = source["original_description"]
        for row in page:
            if not row["is_synced"] or (
                row["expiry_date"] and row["expiry_date"] < now.date().isoformat()
            ):
                continue
            url = row["job_url"]
            if not url:
                continue
            try:
                key = requisition(url)
                event = {
                    "publication_id": row["id"],
                    "source_table": row["source_table"],
                    "job_id": row["job_id"],
                    "job_url": url,
                }
                prev = prior.get(row["id"])
                if check_links and key and key[0] in ("zoho", "smart"):
                    if ("closed", row["id"]) in recorded_actions:
                        stats["closure_signals"] += 1
                        continue
                    tenant = key[:2]
                    if (
                        time.monotonic() - started < max_check_seconds
                        and tenant_unknowns[tenant] < max_tenant_unknowns
                    ):
                        status = listing_status(url)
                        time.sleep(0.8)
                        stats["checked"] += 1
                        stats[f"{key[0]}_{status}"] += 1
                        if status == "unknown":
                            tenant_unknowns[tenant] += 1
                        else:
                            tenant_unknowns[tenant] = 0
                        action = closure_action(row, prev, status, now)
                        if action == "reset" and prev and apply:
                            try:
                                execute(
                                    db.table(REVIEWS)
                                    .delete()
                                    .eq("publication_id", row["id"])
                                    .eq("action", "suspect")
                                )
                            except Exception as exc:
                                stats["row_errors"] += 1
                                print(
                                    f"::warning::Failed reset for publication {row['id']}: {exc}"
                                )
                        if action in ("suspect", "closed"):
                            print(f"{action} publication {row['id']}")
                            if apply:
                                try:
                                    if action == "suspect" and prev:
                                        # Atomic in-place refresh so a failed write never drops the prior suspect window.
                                        updated = execute(
                                            db.table(REVIEWS)
                                            .update(
                                                {
                                                    "source_table": row["source_table"],
                                                    "job_id": row["job_id"],
                                                    "job_url": url,
                                                    "checked_at": now.isoformat(),
                                                }
                                            )
                                            .eq("publication_id", row["id"])
                                            .eq("action", "suspect")
                                        )
                                        if not updated:
                                            execute(
                                                db.table(REVIEWS).insert(
                                                    dict(event, action=action)
                                                )
                                            )
                                    else:
                                        execute(
                                            db.table(REVIEWS).insert(
                                                dict(event, action=action)
                                            )
                                        )
                                    stats[action] += 1
                                    if action == "closed":
                                        recorded_actions.add(("closed", row["id"]))
                                except Exception as exc:
                                    stats["row_errors"] += 1
                                    print(
                                        f"::warning::Failed {action} for publication {row['id']}: {exc}"
                                    )
                            else:
                                stats[action] += 1
                        if status in ("closed", "gone"):
                            stats["closure_signals"] += 1
                            continue
                dup_key = key or ("url", canonical_job_url(url))
                if row["source_table"] == "jobs_sustain" and vehicle_finance_title(
                    row["title"]
                ):
                    action = "irrelevant"
                elif dup_key in originals and key:
                    action = "duplicate"
                else:
                    if key or dup_key[1]:
                        originals.add(dup_key)
                    if not repairs or row["id"] in repaired:
                        continue
                    patch = (experience_patch if experience_only else repair)(row, raw.get((row["source_table"], row["job_id"])))
                    if (
                        not experience_only and "###" in (row["generated_description"] or "")
                        and "generated_description" not in patch
                    ):
                        stats["manual_description_review"] += 1
                        print(f"Review legacy description for publication {row['id']}")
                    if not patch:
                        continue
                    event.update(changes=patch, before_values={k: row[k] for k in patch})
                    action = "repair"
                if not repairs or (experience_only and action != "repair"):
                    continue
                if action in ("duplicate", "irrelevant") and (action, row["id"]) in recorded_actions:
                    continue
                print(
                    f"{action} publication {row['id']} {sorted(event.get('changes', {}))}"
                )
                if apply and repairs:
                    try:
                        execute(db.table(REVIEWS).insert(dict(event, action=action)))
                        stats[action] += 1
                        if action in ("duplicate", "irrelevant"):
                            recorded_actions.add((action, row["id"]))
                    except Exception as exc:
                        stats["row_errors"] += 1
                        print(
                            f"::warning::Failed {action} for publication {row['id']}: {exc}"
                        )
                else:
                    stats[action] += 1
            except Exception as exc:
                stats["row_errors"] += 1
                print(f"::warning::Error processing publication {row.get('id')}: {exc}")
    print("Applied" if apply else "Preview", dict(stats))
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--repairs",
        action="store_true",
        help="Include metadata, duplicate and relevance cleanup",
    )
    parser.add_argument("--skip-links", action="store_true")
    parser.add_argument("--experience-only", action="store_true")
    args = parser.parse_args()
    result = run(
        create_supabase_from_env(),
        apply=args.apply,
        repairs=args.repairs,
        experience_only=args.experience_only,
        check_links=not args.skip_links,
    )
    if result["row_errors"]:
        raise SystemExit(f"{result['row_errors']} publication reviews failed. See warnings above.")
