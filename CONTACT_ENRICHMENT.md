# Contact Enrichment Operator Guide

Automated daily pipeline that resolves every live job posting to the **founder** (companies `<30` employees) or the **hiring manager** (`>=30` employees), stores all evidence and decisions in Supabase, and syncs a live **Job Outreach** tab to Zoho Sheet (leaving the existing `Contacts` tab intact).

Because this repository is public, GitHub Actions logs and uploaded artifacts contain **counts and run health only** — never contact emails, names, or CSV/HTML dumps.

---

## Architecture

```mermaid
flowchart LR
    A["Live Jobs (Supabase)<br/>jobs_uploadable_wp + raw JDs"] --> B["Per-Job Evidence Extraction<br/>(contact_matching.py)"]
    B --> C["Free Company Signals<br/>DNS MX + Site Crawl + Wikidata"]
    C --> D["Optional Paid Waterfall<br/>Apollo → Hunter → Snov<br/>(atomic credit reservation)"]
    D --> E["Supabase (Source of Truth)<br/>company_contacts + job_contacts<br/>+ v_job_outreach_contacts"]
    E --> F["Zoho Sheet (Everyday View)<br/>Job Outreach tab (1 row per job)<br/>Contacts tab left intact"]
```

- **Schedule:** Dispatched daily at `13:00 UTC` (**18:30 IST**) by `github-actions-scheduler`.
- **Workflow:** `.github/workflows/contact-enrichment.yml` (Environment `api_key`, `permissions: {}`, non-canceling concurrency).
- **Routing rule:** `1–29` employees → `founder`; `>=30` employees → `hiring_manager`; missing or cross-threshold ranges (e.g. `11–50`, `20+`) stay `unknown` rather than guessing.
- **No false matches:** Recruiters, HR contacts, generic inboxes, boilerplate/privacy addresses, and unconfirmed executives never populate `Target Email`. Department leads and unverified addresses stay in `Review Email` (`Queue = Check role` or `Check mailbox`).
- **Outreach restrictions:** Warnings such as `"no recruitment agencies"` / Swedish `"undanber"` propagate across every listing sharing that email address (`Restricted = Yes`).

---

## Setup (GitHub Environment: `api_key`)

Open **Repo Settings → Environments → `api_key`**.

### Required Secrets
| Secret | Purpose |
| :--- | :--- |
| `SUPABASE_URL` | Project URL (`https://<ref>.supabase.co`) |
| `SUPABASE_SERVICE_ROLE_KEY` (fallback: `SUPABASE_KEY`) | Service-role key to read live jobs and persist contacts |

### Optional Paid Discovery Secrets (skip with `skip_paid: true` for $0 mode)
| Secret | Default cap | Notes |
| :--- | :--- | :--- |
| `APOLLO_API_KEY` | `75` / month | Role-filtered search + reveal for founders / department hiring managers. Company enrichments count against the cap. |
| `HUNTER_API_KEY` | `50` / month | Domain search (1 credit) + `/v2/email-verifier` (0.5 credit). Rejections remove the bad address and reopen discovery. |
| `SNOV_CLIENT_ID` / `SNOV_CLIENT_SECRET` | `50` / month | v2 async task workflow (company info, prospect search, role-matched email reveal). |

Credits are reserved **atomically before each billable HTTP call** via `public.reserve_enrichment_credit`. A zero cap or unavailable usage ledger pauses paid discovery.

### Zoho Sheet Sync Secrets & Variables
| Name | Kind | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `ZOHO_CLIENT_ID` | Secret | — | Zoho API Console client ID |
| `ZOHO_CLIENT_SECRET` | Secret | — | Zoho API Console client secret |
| `ZOHO_REFRESH_TOKEN` | Secret | — | Scopes: `ZohoSheet.dataAPI.READ,ZohoSheet.dataAPI.UPDATE` |
| `ZOHO_WORKBOOK_ID` | Secret | — | Workbook ID from `.../sheet/open/<WORKBOOK_ID>` |
| `ZOHO_DC` | Variable | `in` | Data center: `in`, `com`, `eu`, `com.au`, `jp` |
| `ZOHO_JOBS_WORKSHEET_NAME` | Variable | `Job Outreach` | Dedicated per-job tab (created automatically if missing) |
| `ZOHO_WORKSHEET_NAME` | Variable | `Contacts` | Legacy company tab — left intact by `--mode jobs` |

---

## Everyday Workflow: Zoho Sheet (`Job Outreach` tab)

One row per job, keyed by `Job Key` (`jobs/<id>` or `jobs_sustain/<id>`), sorted with actionable matches first:

```text
Job Key | Live | Queue | Company | Job Title | Department | Location | Employees | Target Role | Target Email | Contact Name | Contact Title | Email Status | Confidence | Source | LinkedIn | Restricted | Review Email | Review Name | Review Title | Match Status | Evidence | Job URL | Published At | Domain | Company LinkedIn | Synced At
```

- **Queues:** `Verified` (confirmed role + provider-verified email, unrestricted) · `Check mailbox` (confirmed role + MX-only or unverified email) · `Check role` (job lead or department head in `Review Email`) · `Restricted` (this job or another sharing this email restricts outreach) · `Needs research`.
- **Closed / expired jobs:** Never deleted — `Live` flips to `No` via partial update (`worksheet.jsondata.set`), preserving any custom columns you add to the right of column `AA`.
- **Incremental sync:** Unchanged rows are skipped; re-syncing an unchanged board makes zero write calls.
- **Safety:** `ZOHO_JOBS_WORKSHEET_NAME` must differ from `ZOHO_WORKSHEET_NAME`, and row values starting with `=`, `+`, `-`, or `@` are apostrophe-neutralized.

---

## Supabase Schema & Recovery

Apply `sql/contact_enrichment.sql` before enabling the job-level writer (safe to repeat):

- `public.company_contacts` — company headcount, site/Wikidata signals, `discovery` ledger, `manual_override` lock.
- `public.job_contacts` — raw JD evidence plus per-job `outreach` JSON decision (written via `public.save_job_contacts`).
- `public.enrichment_api_usage` — monthly credit ledger (reserved via `public.reserve_enrichment_credit`).
- `public.v_job_outreach_contacts` — live-only view (`security_invoker = true`, service-role only) preserving all v2 columns and appending `match_status`, `match_evidence`, `review_email`, `outreach_restricted`, `review_name`, `review_title`.

If the Zoho Sheet tab is ever deleted or out of sync, the next `python zoho_sync.py --mode jobs` rebuilds it from `public.v_job_outreach_contacts`.

---

## Manual Runs

### GitHub Actions (`Actions → Contact enrichment → Run workflow`)
- **`skip_paid: true`** — Run free checks (JD, MX, site crawl, Wikidata) + live DB write + Zoho `Job Outreach` sync without spending any API credits.
- **`zoho_verify: true`** — Read-only check of OAuth token, `Job Outreach` tab existence, and Row 1 headers.
- **`dry_run: true`, `sync_zoho: true`** — Preview counts only (no Supabase or Zoho writes).
- **`days: "0"`** (default) — Process all live published unexpired jobs; set e.g. `30` to narrow the window.
- **`only_missing_headcount: true` / `only_missing_contacts: true`** — Target gaps only (`manual_override = true` is always preserved).
- **`smoke_test: true`** — Validate configured enrichment API keys without spending credits.

### Locally (including optional CSV / HTML report)
```bash
# Dry-run offline snapshot with local CSV exports (no Supabase/Zoho writes)
python contact_enrichment.py --dry-run --skip-paid \
  --csv-out artifacts/companies.csv \
  --job-csv-out artifacts/job_contacts.csv \
  --email-csv-out artifacts/target_emails.csv \
  --summary-out artifacts/summary.json

# Optional local HTML report (not uploaded in CI)
python enrichment_report.py \
  --csv artifacts/job_contacts.csv \
  --summary artifacts/summary.json \
  --out artifacts/outreach_report.html

# Verify or sync Zoho Sheet Job Outreach tab
python zoho_sync.py --mode jobs --verify
python zoho_sync.py --mode jobs
```

---

## Using `manual_override`

Lock a human-verified company contact or headcount so automation never overwrites it:

```sql
update public.company_contacts
set
  employee_count = 120,
  headcount_source = 'manual',
  manual_override = true,
  updated_at = now()
where domain = 'example.com';
```

Updating `updated_at` immediately invalidates stale matches in `public.v_job_outreach_contacts` until the next pipeline run recomputes them with the locked value.

---

## Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| `Outreach database preflight failed` | Migration not applied or non-service-role key | Apply `sql/contact_enrichment.sql` and verify `SUPABASE_SERVICE_ROLE_KEY`. |
| Paid discovery pauses with `Paid discovery paused` | Zero cap or ledger load failure | Check `select * from public.enrichment_api_usage order by month desc, provider;`. |
| Zoho `Row 1 header mismatch` | Column in `A1:AA1` renamed/reordered | Restore the 27 headers listed above (extra columns past `AA` are preserved). |
| Zoho `ZOHO_JOBS_WORKSHEET_NAME must differ` | Both tab variables point to the same tab | Keep `Contacts` intact and set `ZOHO_JOBS_WORKSHEET_NAME` to `Job Outreach`. |
| Zoho `Access Denied` / token throttle | Zoho caps refresh calls at 10 / 10 min | Wait 10–15 minutes; `zoho_sync.py` caches tokens in memory (max 2 refreshes/run). |
