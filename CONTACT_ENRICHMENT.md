# Contact Enrichment Operator Guide

Automated daily pipeline that enriches live jobs with **founder contacts** (companies `<30` employees) or **recruiter / TA-first contacts** (`>=30` employees), generates an offline outreach dashboard with Priority Queue + Draft helper, and optionally syncs leadership-ready rows to Zoho Sheet.

Safety rules enforced in code: **no LinkedIn scraping, no SMTP probing, no email guessing, no automated email sending**, and strict SSRF + `robots.txt` limits on company website fetches.

---

## Architecture

```mermaid
flowchart LR
    A["Live Jobs (Supabase)<br/>jobs_uploadable_wp + raw JDs"] --> B["JD Extraction & Consensus<br/>(Free, boilerplate-filtered)"]
    B --> C["DNS MX + Site Crawl + Wikidata<br/>(JSON-LD, P856-verified CC0 API, robots.txt)"]
    C --> D["Optional API Waterfall<br/>Apollo → Hunter → Snov<br/>(CreditTracker + JD skip gate)"]
    D --> E["Supabase<br/>job_contacts + company_contacts<br/>+ enrichment_api_usage"]
    E --> F["Artifacts (30-day retention)<br/>CSV + summary.json + outreach_report.html<br/>(P0–P3 queue + Draft helper)"]
    E --> G["Optional Zoho Sheet Sync<br/>zoho_sync.py (header check, <=1,000/call)"]
```

- **Schedule:** Dispatched daily at `13:00 UTC` (**18:30 IST**) by `github-actions-scheduler`. The workflow file itself uses `workflow_dispatch:` only.
- **Workflow:** `.github/workflows/contact-enrichment.yml` (uses GitHub Environment `api_key`, `permissions: {}`, non-canceling concurrency).
- **20–45 employee fuzzy band:** Still assigns a primary contact, and keeps the opposite role (founder vs recruiter) inside `alt_contacts` for quick human switching.

---

## Setup Checklist (GitHub Environment: `api_key`)

Open **Repo Settings → Environments → `api_key`**.

### Required Secrets
| Secret | Purpose |
| :--- | :--- |
| `SUPABASE_URL` | Project URL (e.g. `https://<ref>.supabase.co`) |
| `SUPABASE_SERVICE_ROLE_KEY` (fallback: `SUPABASE_KEY`) | Service-role key used to read live jobs and upsert contacts |

### Optional Enrichment API Secrets (leave blank for $0 mode)
| Secret | Free-tier default cap | Notes |
| :--- | :--- | :--- |
| `APOLLO_API_KEY` | `75` / month | Runs health check, org enrichment, people search, and match. Auto-disables on `401`/`403`. Skipped when `jd_consensus` already has a valid direct email. |
| `HUNTER_API_KEY` | `50` / month | Domain-search fallback (1 credit on non-empty results) + `/v2/email-verifier` (0.5 credit) to upgrade `mx_valid` direct named emails. |
| `SNOV_CLIENT_ID` | `50` / month | Paired with `SNOV_CLIENT_SECRET`; final fallback. |
| `SNOV_CLIENT_SECRET` | — | Paired with `SNOV_CLIENT_ID`. |

### Optional Zoho Sheet Sync Secrets
If omitted during normal sync, `zoho_sync.py` skips cleanly (exit `0`, `{"skipped": true, "reason": "missing_zoho_credentials"}`). With `--verify`, missing credentials exit `1` so misconfiguration fails fast.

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

Before every write, `zoho_sync.py` calls `verify_headers(client)` against Row 1 (`range.content.get`) and aborts loudly if any column in `A1:R1` is missing, renamed, or reordered (blank Row 1 is allowed for a brand-new tab; extra human columns past column R are ignored). Existing rows are matched by `Domain` across all pages (`records_start_index` + `count=1000`) and updated in place; new domains are appended in batches of up to 1,000 rows.

---

## Free Intelligence, Wikidata & Credit Optimization

- **Wikidata (CC0, $0/mo, no key):** Queries `wbsearchentities` + `wbgetentities` and strictly requires `P856` (official website) to match the company domain before trusting any claim. Extracts `P1128` employees (`headcount_source="wikidata"`), `P4264` company LinkedIn slug, `P112` founders, and current `P169` CEO (`provider="wikidata"`). Disable with `--skip-wikidata`.
- **Headcount precedence:** `apollo` > `jsonld` > `wikidata` > `snov` > `site_text`.
- **Gap-only re-runs:** Use `--refresh-days 0` to force re-enrichment, `--only-missing-headcount` to target domains without `employee_count`, or `--only-missing-contacts` to target domains without email or LinkedIn (`manual_override = true` is always protected).
- **Smart paid gating:** Apollo/Hunter/Snov domain-search credits are skipped whenever `jd_consensus` already found a valid direct email (`mx_valid is not False`). When `HUNTER_API_KEY` is set, `/v2/email-verifier` (0.5 credit) upgrades `mx_valid` direct named emails to `verified` / `invalid`.

---

## Reading Contact Tags & Priority Queue

### Outreach Priority Queue (HTML Report)
| Tier | Rule |
| :--- | :--- |
| `P0` Ready to email | Direct named / JD email with `verified` or `mx_valid` status |
| `P1` Connect on LinkedIn | Named person with validated `/in/` URL (no direct email) |
| `P2` Generic inbox | Valid `general_inbox` email (e.g. `hr@`, `careers@`) |
| `P3` Needs research | No actionable email or LinkedIn lead yet |

- Click any Priority Queue card or filter pill to slice the table.
- Rows with an email include a **Draft** button opening an editable 3-line intro modal (`<30` Founder vs `>=30` Recruiter/TA) with **Copy draft** and a sanitized `mailto:` link (nothing is auto-sent).
- **Keyboard shortcuts:** `/` focuses search · `j` / `k` moves row focus · `Enter` toggles row drawer · `Esc` closes modal / clears search / collapses drawers.
- The **Data Health & Mail Provider Diagnostics** panel shows `M365` / `Google Workspace` / `Proofpoint` / `Zoho` / `Custom` counts (from `summary.json` or CSV `mx:*` notes fallback), missing headcounts, errors, and credit usage.

### `confidence` & `primary_email_verified`
| `confidence` | Meaning |
| :--- | :--- |
| `high` | Direct named email for the target role, provider-verified |
| `medium` | Direct email with `mx_valid`, or strong named LinkedIn lead |
| `low` | Generic inbox or weak fallback lead — review before outreach |
| `none` | No usable email or LinkedIn URL found yet |

`primary_email_verified` (**Email Status**): `verified` · `mx_valid` (active DNS MX, no SMTP probing) · `unverified` · `invalid` (null/missing MX or bounced check) · `unknown`.

`primary_email_type`: `founder_or_exec` · `hiring_manager_jd` · `recruiting_hr` · `direct_named` · `general_inbox` · `none`.

---

## Using `manual_override`

Lock a human-verified contact so automated runs (including `refresh_days=0` and `--only-missing-*`) never overwrite it:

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

Setting `updated_at = now()` also queues the row for the next Zoho Sheet sync (`updated_at > synced_to_zoho_at`). Set `manual_override = false` to hand the domain back to automation.

---

## Running Manually (Dry Run, Smoke Test & Zoho Verify)

### Via GitHub Actions (`Actions → Contact enrichment → Run workflow`)
- **`smoke_test: true`** — Checks whichever API keys are configured in `api_key` (no enrichment, DB writes, or Zoho sync).
- **`zoho_verify: true`** — Read-only Zoho check (OAuth token + workbook/tab reachability + Row 1 header check); skips enrichment/report and fails fast on missing creds or mismatched headers.
- **`dry_run: true`, `limit: "10"`** — Enriches 10 domains without writing Supabase or Zoho; builds CSV + JSON + HTML artifacts.
- **`refresh_days: "0"`** — Forces refresh of stale/fresh domains (still respects `manual_override`).
- **`only_missing_headcount: true` / `only_missing_contacts: true`** — Spends run time/credits only on gaps.
- **`days: "0"`** — Processes all live jobs instead of the last 30 days.
- **`sync_zoho: true`** — Runs Zoho sync (dry-run CSV preview when `dry_run: true`).

### Locally
```bash
# 1) Validate configured enrichment API keys (no DB writes)
python contact_enrichment.py --smoke-test --summary-out artifacts/summary.json

# 2) Dry-run gap domains only (0 Supabase writes; add --skip-wikidata to stay offline)
python contact_enrichment.py --dry-run --days 30 --refresh-days 0 \
  --only-missing-contacts --limit 10 \
  --csv-out artifacts/contacts_export.csv \
  --summary-out artifacts/summary.json

# 3) Build offline interactive HTML dashboard (works with CSV alone too)
python enrichment_report.py \
  --csv artifacts/contacts_export.csv \
  --summary artifacts/summary.json \
  --out artifacts/outreach_report.html

# 4) Verify Zoho OAuth, tab, and Row 1 headers (read-only; exits 1 on failure)
python zoho_sync.py --verify

# 5) Preview actionable Zoho Sheet rows from local CSV (0 Zoho/Supabase writes)
python zoho_sync.py --dry-run --csv-in artifacts/contacts_export.csv --only-actionable --limit 25
```

---

## Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| Apollo returns `401` / `403` and stops | Key revoked or plan lacks `mixed_people/api_search` | Verify `APOLLO_API_KEY` in `api_key`; run `smoke_test: true`. Hunter/Snov continue automatically. |
| Provider spends `0` credits suddenly | Monthly limit reached in `public.enrichment_api_usage` | Check `select * from public.enrichment_api_usage order by month desc, provider;`, wait for next month, or raise `*_MONTHLY_LIMIT`. |
| Zoho `--verify` fails with `missing_zoho_credentials` | One or more `ZOHO_*` secrets unset | Add all 4 secrets (`ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN`, `ZOHO_WORKBOOK_ID`) in `api_key`. |
| Zoho `Row 1 header mismatch` | Renamed, missing, or reordered column in `A1:R1` | Match the exact 18 headers listed in One-Time Zoho Sheet Setup (case-sensitive) and re-run `--verify`. |
| Zoho `invalid_client` or `invalid_code` | Whitespace, expired refresh token, or wrong `ZOHO_DC` | Confirm `ZOHO_DC` matches your Zoho account region (`in`, `com`, `eu`, `com.au`, `jp`). |
| Zoho `Access Denied` / too many requests | Zoho throttles OAuth refresh calls to **10 / 10 min** | Wait 10–15 minutes. `zoho_sync.py` caches the 1h token in memory and caps refreshes at 2 per run. |
| Zoho `worksheet not found` / `error_code 2863` | Tab name mismatch | Match `ZOHO_WORKSHEET_NAME` (default `Contacts`, case-sensitive). |
| Zoho sync partially failed | Network blip or `429`/`5xx` on a later batch | Safe to re-run: `synced_to_zoho_at` is updated in Supabase **only** for batches that succeeded. |

---

## Upgrading Free → Paid (1 Env Change)

No code changes are needed. Update the monthly cap variable(s) in **GitHub Settings → Environments → `api_key` → Variables**:

- `APOLLO_MONTHLY_LIMIT` (e.g. `75` → `2000`)
- `HUNTER_MONTHLY_LIMIT` (e.g. `50` → `500`)
- `SNOV_MONTHLY_LIMIT` (e.g. `50` → `1000`)

The next scheduled or manual run picks up the new budget immediately via `CreditTracker`.
