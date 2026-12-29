# Contact Enrichment Operator Guide

Automated daily pipeline that enriches live jobs with **founder contacts** (companies `<30` employees) or **recruiter / TA-first contacts** (`>=30` employees), generates an offline HTML outreach dashboard, and optionally syncs leadership-ready rows to Zoho Sheet.

Safety rules enforced in code: **no LinkedIn scraping, no SMTP probing, no email guessing, no automated email sending**, and strict SSRF + `robots.txt` limits on company website fetches.

---

## Architecture

```mermaid
flowchart LR
    A["Live Jobs (Supabase)<br/>jobs_uploadable_wp + raw JDs"] --> B["JD Extraction & Consensus<br/>(Free, boilerplate-filtered)"]
    B --> C["DNS MX + Company Site Crawl<br/>(JSON-LD, team pages, robots.txt)"]
    C --> D["Optional API Waterfall<br/>Apollo → Hunter → Snov<br/>(CreditTracker budget-gated)"]
    D --> E["Supabase<br/>job_contacts + company_contacts<br/>+ enrichment_api_usage"]
    E --> F["Artifacts (30-day retention)<br/>CSV + summary.json + outreach_report.html"]
    E --> G["Optional Zoho Sheet Sync<br/>zoho_sync.py (<=1,000 rows/call)"]
```

- **Schedule:** Daily at `13:00 UTC` (**18:30 IST**), 1.5 hours after the 17:00 IST Level 5 runs, dispatched by `github-actions-scheduler` (`wrangler deploy` from `github-actions-scheduler/` after merging to activate the 4th Cron Trigger).
- **Workflow:** `.github/workflows/contact-enrichment.yml` (uses GitHub Environment `api_key`, `permissions: {}`, non-canceling concurrency).
- **20–45 employee fuzzy band:** Still assigns a primary contact, and keeps the opposite role (founder vs recruiter) inside `alt_contacts` for quick human switching.

---

## Setup Checklist (GitHub Environment: `api_key`)

Open **Repo Settings → Environments → `api_key`**.

### Required Secrets
| Secret | Purpose |
| :--- | :--- |
| `SUPABASE_URL` | Project URL (e.g. `https://<ref>.supabase.co`) |
| `SUPABASE_SERVICE_ROLE_KEY` | **Required for writes:** `company_contacts`, `job_contacts`, and `enrichment_api_usage` have RLS enabled (`service_role` only). Workflow falls back to `SUPABASE_KEY` if set, which fails with `42501` when `SUPABASE_KEY` is the `anon` key. |

### Optional Enrichment API Secrets (leave blank for $0 mode)
| Secret | Free-tier default cap | Notes |
| :--- | :--- | :--- |
| `APOLLO_API_KEY` | `75` / month | Runs health check, org enrichment, people search, and match. Auto-disables on `401`/`403`. |
| `HUNTER_API_KEY` | `50` / month | Fallback only when no direct email is found yet. Counts credit only on non-empty results. |
| `SNOV_CLIENT_ID` | `50` / month | Paired with `SNOV_CLIENT_SECRET`; used as final fallback. |
| `SNOV_CLIENT_SECRET` | — | Paired with `SNOV_CLIENT_ID`. |

### Optional Zoho Sheet Sync Secrets
If omitted, `zoho_sync.py` skips cleanly (exit `0`, `{"skipped": true, "reason": "missing_zoho_credentials"}`).

| Secret | Where to find it |
| :--- | :--- |
| `ZOHO_CLIENT_ID` | Zoho API Console (`api-console.zoho.in` / `.com` / `.eu` / `.com.au` / `.jp`) → Self Client / Server-based app |
| `ZOHO_CLIENT_SECRET` | Same Zoho API Console client |
| `ZOHO_REFRESH_TOKEN` | Generated with scopes `ZohoSheet.dataAPI.READ,ZohoSheet.dataAPI.UPDATE` |
| `ZOHO_WORKBOOK_ID` | Document ID from your Zoho Sheet URL: `.../sheet/open/<WORKBOOK_ID>` |

### Environment Variables (non-secret)
| Variable | Default | Description |
| :--- | :--- | :--- |
| `APOLLO_MONTHLY_LIMIT` | `75` | Hard monthly credit cap enforced by `CreditTracker` |
| `HUNTER_MONTHLY_LIMIT` | `50` | Hard monthly credit cap enforced by `CreditTracker` |
| `SNOV_MONTHLY_LIMIT` | `50` | Hard monthly credit cap enforced by `CreditTracker` |
| `ZOHO_WORKSHEET_NAME` | `Contacts` | Exact tab name in the Zoho workbook (case-sensitive) |
| `ZOHO_DC` | `in` | Zoho data center: `in`, `com`, `eu`, `com.au`, or `jp` |

### One-Time Zoho Sheet Setup
Create a worksheet tab matching `ZOHO_WORKSHEET_NAME` (default `Contacts`) and put these **exact 18 column headers** in Row 1 (`A1:R1`):

```text
Domain | Company | Jobs 30d | Employees | Headcount Source | Size Bucket | Target Role | Contact Name | Title | Email | Email Type | Email Status | LinkedIn | Company LinkedIn | Confidence | Source | Notes | Updated At
```

Existing rows are matched by `Domain` and updated in place; new domains are appended in batches of up to 1,000 rows.

---

## Reading Contact Tags

### `confidence`
| Value | Meaning |
| :--- | :--- |
| `high` | Direct named email for the right target role, provider-verified (or strong direct JD match with valid MX) |
| `medium` | Useful direct email with `mx_valid` (unverified by provider), or strong named LinkedIn lead |
| `low` | Generic inbox (e.g. `hr@`, `careers@`) or weak fallback lead — review before outreach |
| `none` | No usable email or LinkedIn URL found yet |

### `primary_email_verified` (shown as **Email Status** in Zoho Sheet)
| Value | Meaning |
| :--- | :--- |
| `verified` | Provider explicitly verified deliverability |
| `mx_valid` | Domain has active DNS MX records (not mailbox-verified; no SMTP probing is done) |
| `unverified` | Email extracted, deliverability not yet confirmed |
| `invalid` | Domain has null/missing MX or invalid address — do not email |
| `unknown` | No email present or MX lookup unavailable |

### `primary_email_type`
`founder_or_exec` · `hiring_manager_jd` · `recruiting_hr` · `direct_named` · `general_inbox` · `none`

---

## Using `manual_override`

When a human researches or corrects a contact, set `manual_override = true` in Supabase so automated runs **never overwrite** it (even after the 90-day refresh window):

```sql
update public.company_contacts
set
  primary_name = 'Priya Nair',
  primary_title = 'Head of Talent Acquisition',
  primary_email = 'priya.nair@example.com',
  primary_email_type = 'recruiting_hr',
  primary_email_verified = 'verified',
  confidence = 'high',
  notes = 'Manually confirmed via intro call',
  manual_override = true,
  updated_at = now()
where domain = 'example.com';
```

Setting `updated_at = now()` also triggers the next Zoho Sheet sync to update that row automatically because `updated_at > synced_to_zoho_at`.

To let automation manage the domain again later, set `manual_override = false`.

---

## Running Manually (Dry Run & Smoke Test)

### Via GitHub Actions
Go to **Actions → Contact enrichment → Run workflow**:
- **`smoke_test: true`** — Checks whichever API keys are configured in `api_key` without running full enrichment, writing Supabase, or syncing Zoho.
- **`dry_run: true`, `limit: "10"`** — Runs live free checks (and optionally read-only lookups) for 10 domains, skips Supabase writes, builds CSV + JSON + HTML artifacts, and never writes to Zoho Sheet.
- **`days: "0"`** — Processes all live jobs instead of just the last 30 days.
- **`sync_zoho: true`** — Forces the Zoho sync step (in `dry_run: true`, runs `zoho_sync.py --dry-run --csv-in artifacts/contacts_export.csv` instead of writing).

### Locally
```bash
# 1) Validate configured API keys (no DB writes)
python contact_enrichment.py --smoke-test --summary-out artifacts/summary.json

# 2) Dry-run 10 domains (0 Supabase writes)
python contact_enrichment.py --dry-run --days 30 --limit 10 \
  --csv-out artifacts/contacts_export.csv \
  --summary-out artifacts/summary.json

# 3) Build offline interactive HTML dashboard
python enrichment_report.py \
  --csv artifacts/contacts_export.csv \
  --summary artifacts/summary.json \
  --out artifacts/outreach_report.html

# 4) Preview Zoho Sheet mapping from local CSV (0 Zoho/Supabase writes)
python zoho_sync.py --dry-run --csv-in artifacts/contacts_export.csv --limit 25
```

---

## Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| Apollo returns `401` / `403` and stops | Key revoked, wrong tier/plan for `mixed_people/api_search`, or key scoped incorrectly | Verify `APOLLO_API_KEY` in `api_key` environment; run `smoke_test: true`. Hunter/Snov continue automatically as fallback. |
| Provider spends `0` credits suddenly | Monthly limit reached in `public.enrichment_api_usage` | Check `select * from public.enrichment_api_usage order by month desc, provider;`. Wait for next month or raise the matching `*_MONTHLY_LIMIT` env var. |
| Zoho `invalid_client` or `invalid_code` | Secret copied with whitespace, expired refresh token, or **wrong `ZOHO_DC`** | Confirm `ZOHO_DC` matches the region where your Zoho app and Sheet live (`in`, `com`, `eu`, `com.au`, `jp`). |
| Zoho `Access Denied` / too many requests | Zoho throttles OAuth refresh calls to **10 per 10 minutes** | Wait 10–15 minutes before retrying. `zoho_sync.py` caches the 1-hour token in memory and refreshes at most once per run (2 max on `401`). |
| Zoho `worksheet not found` / `error_code 2863` | Tab name mismatch | Ensure the tab name in Zoho Sheet matches `ZOHO_WORKSHEET_NAME` (default `Contacts`, case-sensitive) and Row 1 has the 18 headers. |
| Zoho sync partially failed | Network blip or HTTP `429`/`5xx` on a later batch | Safe to re-run `python zoho_sync.py`: `synced_to_zoho_at` is updated in Supabase **only** for batches that succeeded. |
| HTML report missing or sparse | `smoke_test: true` ran, or 0 stale domains needed processing | Check `artifacts/summary.json` (`skipped_fresh_or_override` vs `companies_processed`). |

---

## Upgrading Free → Paid (1 Env Change)

No code changes are needed. Update the monthly cap variable(s) in **GitHub Settings → Environments → `api_key` → Variables**:

- `APOLLO_MONTHLY_LIMIT` (e.g. `75` → `2000`)
- `HUNTER_MONTHLY_LIMIT` (e.g. `50` → `500`)
- `SNOV_MONTHLY_LIMIT` (e.g. `50` → `1000`)

The next scheduled or manual run picks up the new budget immediately via `CreditTracker` while keeping all safety rules, caching, and deduplication unchanged.
