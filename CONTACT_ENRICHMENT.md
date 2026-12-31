# Contact Enrichment Operator Guide

Automated daily pipeline that resolves every live job posting to **founders and co-founders** (companies `<30` employees) or **hiring managers for that opening** (`>=30` employees), stores all evidence and decisions in Supabase, and syncs a live **Job Outreach** tab to Zoho Sheet (leaving the legacy `Contacts` tab frozen and untouched — rename it to `Contacts (Legacy)` in Zoho if desired).

Because this repository is public, GitHub Actions logs and uploaded artifacts contain **counts and run health only** — never contact emails, names, or CSV/HTML dumps.

---

## Start with Verified Leads

Use **Verified Leads** for outreach. Each email appears once. A single live listing must support the named person, role match, verified business mailbox, company, evidence and job link. Conflicting names, invalid addresses, restricted contacts and tracker holds are excluded. When several listings qualify, the sheet shows the newest one and counts the qualifying jobs. Every live sync reads the sheet back and checks the email set, names, companies and job URLs.

- **Outreach Tracker** keeps manual fields in columns I–L. Enter Status, Owner, Last Contacted and Next Follow-up here. Use ISO dates such as `2026-12-31`. A last contact within seven days holds the entire company. An unreadable date holds the company until corrected. Status values `Do not contact`, `DNC`, `Bounced`, `Unsubscribed` and `Opt out` suppress the address across listings. Changes take effect on the next sync. The tracker retains history even after a job closes.
- **Priority People** keeps one row per person. Filter Open Jobs above zero and sort Rank ascending. The live workspace checks the saved tier, rank and sample job link after sync. Human columns stay attached to the original person.
  - **A · Confirmed** requires the Verified Leads checks. Founders at small employers have a separate founder label with no assertion of vacancy ownership.
  - **B · Inferred decision-maker** (80–100) and **C · Inferred influencer** (60–79) require a named manager with a verified employer mailbox and supporting evidence on one opening. Check the sample job and Reason before contacting anyone. Neither tier establishes hiring responsibility.
  - Scores use 25 points for a verified company-domain address, 25 for department, 20 for management, 15 for a matching location or business unit and 15 for an exact reporting title. Missing identity, explicit country conflicts, conflicting names and unsafe links prevent inference. Research rows have no qualifying score. A verified mailbox cannot prove current employment or role by itself.
- **Department Gaps** lists unresolved company and department pairs with unrestricted openings. Filter Open Jobs above zero for current gaps.
- **Job Outreach** includes individual job decisions and restrictions. No workflow sends messages.

In **Actions → Contact enrichment**, use `stage=zoho` to refresh the sheets from saved evidence without calling discovery providers. Use `stage=llm` to resume extraction for job descriptions. Successful grounded results are cached per company and reused using a fingerprint of the prompt version, source, job title and URL. Failed calls remain eligible on future runs. Use `rediscover=true` with the normal stage to prioritize uncovered departments and locations, including employers that already have a contact. Full runs also revisit up to five cached employers within the shared web budget. Use `skip_paid=true` to withhold paid contact credentials. The workflow serializes writes across branches.

## Architecture

```mermaid
flowchart LR
    A["Live Jobs (Supabase)<br/>jobs_uploadable_wp + raw JDs"] --> B["Per-Job Evidence Extraction<br/>(contact_matching.py + optional llm_extract.py)"]
    B --> C["Free Company Signals<br/>DNS MX + Site Crawl/SPA + Wikidata<br/>+ free_headcount.py + web_discovery.py"]
    C --> D["Optional Paid Waterfall<br/>Apollo → Hunter → Snov<br/>(atomic credit reservation)"]
    D --> E["Supabase (Source of Truth)<br/>company_contacts + job_contacts<br/>+ v_job_outreach_contacts"]
    E --> F["Zoho Sheet & Priority Rollup<br/>Job Outreach tab + outreach_priority.py"]
```

- **Schedule:** Dispatched daily at `13:00 UTC` (**18:30 IST**) by `github-actions-scheduler`. Full unfiltered live runs with paid calls enabled resume the GetProspect backlog against the saved company cache before syncing Zoho. It checks credit availability first. No top-up is requested.
- **Workflow:** `.github/workflows/contact-enrichment.yml` (Environment `api_key`, `permissions: {}`, non-canceling concurrency).
- **Routing rule:** `1–29` employees → `founder`; `>=30` employees → `hiring_manager`; a range qualifies only when every supported value selects the same role. For example, `1–10` qualifies for founders and `500+` for managers. `11–50` stays unknown. When sources disagree on the number but agree on the role, Employees shows the spread (`reported_range`) and the exact count stays blank in Supabase. Weak prose/JD/LLM/SPA mentions never veto authoritative agreement on `<30` vs `>=30`; only a genuine cross-30 authoritative conflict stays `conflict` and blocks paid calls. Inspect `company_contacts.discovery.headcount_claims`, `headcount_evidence`, `listing_bands`, `reported_bands`, and `site_bands` (summarized in Zoho Col V `Evidence`). Provider estimates can be outdated: an Apollo startup estimate smaller than the number of distinct open job titles triggers a recheck, and `apollo <= 2` (when unlocked, `discovery.free_headcount_statuses` is empty, and `--skip-free-headcount` is not set) triggers a one-time recheck against free registries.
- **Published addresses** can fill a missing mailbox for an explicitly named supervisor when another live listing for the same domain prints the matching full name and address. An address found separately on the company website goes to review unless independently verified. Recruitment mailboxes identified in other live listings for the domain are excluded.
- **Matching** uses the job title first, then the board department. A backend developer and an account executive at the same company get separate engineering and sales leads. Only a listing-specific hiring or reporting relationship confirms a manager. Founders can be shared across live listings for the same domain.
- **No false matches:** Recruiters, HR contacts, generic inboxes, boilerplate/privacy addresses, and unconfirmed executives never populate `Target Email`. Department leads and unverified addresses stay in `Review Email` (`Queue = Check role` or `Check mailbox`).
- **Outreach restrictions:** Warnings such as `"no recruitment agencies"` / Swedish `"undanber"` propagate across every listing sharing that email address (`Restricted = Yes`).

---

## Free website & public discovery

All new free layers run by default with zero required secrets and zero paid credit burn (each can be skipped individually via CLI or workflow inputs):

- **Site crawl + SPA/CMS extraction (`spa_extract.py`):** Prioritizes named supervisors, founders, and departments with open jobs across English and Nordic/DE/FR navigation terms; reads up to 1.5 MiB per page, deduplicates identical SPA HTML shells, follows up to 2 child sitemaps from a `<sitemapindex>` (1 level, non-recursive), parses Next.js (`__NEXT_DATA__`, App Router RSC), Nuxt, SvelteKit, Remix, Astro, Gatsby, and generic JSON data islands, and probes up to 3 same-origin public CMS endpoints (`/_next/data/...`, `/wp-json/wp/v2/pages|users`) when hints exist.
- **Free public headcount (`free_headcount.py`):** Resolves unknown domains without inventing midpoints via conservative open-role floors (`>=30` distinct live titles → `listing_range`), SEC EDGAR 10-K/20-F (`SEC_EDGAR_USER_AGENT` optional), UK Companies House (`COMPANIES_HOUSE_API_KEY` optional), Nordic registries (`allabolag.se`, `proff.*`, `bolagsfakta.se`), and Wikipedia infoboxes. Fresh Wikidata `P1128` stays exact; 3–5 year old large (`>=200`) disclosures emit a conservative `(30, 5_000_000)` `reported_range` floor. Conflicting claims always block paid reveals.
- **Public web discovery (`web_discovery.py`):** Runs during targeted rediscovery or when JD + site + Wikidata find zero target emails, using the GitHub public API (Actions supplies `github.token` as `GITHUB_TOKEN`, optional locally) plus up to six searches per domain, rotating across departments and locations with job reporting titles first and press-release hints. Search tries TinySearch first, including targeted public LinkedIn profile queries. Exa Lite and Tavily Basic provide alternative indexes when configured. TinyFetch can read sparse first-party team pages after a successful direct fetch. API failures stop that provider for the run. Remaining queries use the next available provider, ending with DuckDuckGo (or Brave if configured locally). Circuit-breaks immediately on 403/429/CAPTCHA with zero retries or bypasses. Discovered emails stay `"unverified"` (review-only) until verified.
- **Optional grounded Groq fallback (`llm_extract.py`):** Groq only uses `API_KEY1`. An optional `GEMINI_API_KEY` enables Google fallback on public text. Free-tier Google requests may be used for product improvement. Leave it unset to keep Google disabled. Request starts are spaced at least 7 seconds apart within the run, including model fallbacks. Default budget is `--llm-max-calls 50` (configurable via workflow input `llm_max_calls`), prioritized as: (1) reserved `llm_site` slice (1/domain for `headcount_sources.none` / missing-contact domains), (2) known-size ambiguous `job_lead` / `Job contact` JDs with an already-published non-recruiter work email (deduped by email, max 2/domain), and (3) strict-trigger contact-less JDs round-robin (bare `contact` / `employees?` triggers excluded). Drops any claim not grounded verbatim in the exact source window sent to the model. Per-kind/model/status counts appear in `summary["llm_status"]`.
- **Zero-PII funnels (`summary.json` & Job Summary):** Counts-only dicts `jd_email_funnel`, `headcount_miss_reasons`, `free_headcount_statuses`, `web_discovery_statuses`, and `llm_status` attribute every dropped JD email, unresolved headcount, and provider/LLM outcome without logging domains, names, or emails.
- **Priority rollup (`outreach_priority.py`):** Deduplicates per-job outreach rows into a scored person-level priority queue (`<30` founder > `30+` hiring manager > dept lead > LinkedIn > gaps) and ranks uncontacted `(domain, department)` gaps. Only counts-only metrics appear in `summary["priority"]` and GitHub Actions summaries (`verified_matched_count + verified_review_count` excludes restricted, `EXCLUDED_*`, and `P9` rows, so `email_status_counts.verified` may be higher); local CSVs (`--priority-csv-out`, `--priority-gaps-csv-out`) stay offline and are never uploaded to public CI. With `--include-priority`, `zoho_sync.py --mode jobs` also syncs the deduplicated `Priority People` Zoho tab.

The crawler uses the employer’s own website. It follows up to three levels of links and tries the first-party sitemap when navigation offers no relevant team links. Normal host, redirect, robots, byte, and time limits apply to all HTTP calls.

The first free run with crawling enabled revisits older unlocked company records once. Set `--limit` to process a smaller batch. Check the Evidence column for the public page that supplied a work address. A name match alone stays in review.

## Setup (GitHub Environment: `api_key`)

Open **Repo Settings → Environments → `api_key`**.

Optional search secrets are independent. Leave search keys unset for the original search behavior. `EXA_API_KEY` enables Exa Lite with up to 35 requests per run. Live search and fetch reservations persist across workers and runs. Dry runs do not write reservations and can still use search quota.

- `TINYFISH_API_KEY` enables TinySearch. Use the Hobby plan. All workers share 150 attempts per run, spaced at least 2.1 seconds apart.
- `TAVILY_API_KEY` enables Tavily Basic. All workers share 30 attempts per run, spaced at least 1.1 seconds apart. One daily run uses at most 930 credits in a 31-day month. Manual reruns share the provider account quota but start fresh run budgets.

Search sends public company, domain and role queries to the configured providers, including on dry runs. Use `skip_web_discovery` to avoid search usage. Check the web discovery statuses in the run summary for API failures and exhausted budgets.

### Required Secrets
| Secret | Purpose |
| :--- | :--- |
| `SUPABASE_URL` | Project URL (`https://<ref>.supabase.co`) |
| `SUPABASE_SERVICE_ROLE_KEY` (fallback: `SUPABASE_KEY`) | Service-role key to read live jobs and persist contacts |

### Optional Paid Discovery Secrets

The GitHub Actions workflow defaults to `skip_paid: false` (Apollo and Hunter enabled and capped; Snov stays disabled when unconfigured). The CLI defaults to `--skip-paid` (pass `--use-paid` to enable capped providers locally).
| Secret | Default cap | Notes |
| :--- | :--- | :--- |
| `APOLLO_API_KEY` | `75` / month | Role-filtered search + reveal for founders / department hiring managers. `organizations/enrich` is capped at `APOLLO_MAX_ORG_ENRICH=10` calls/run (`--apollo-max-org-enrich`, highest `-jobs_30d` unknown domains after free + `llm_site` headcount) so `people/match` keeps budget priority. |
| `HUNTER_API_KEY` | `50` / month | Two-pass priority: `/v2/email-verifier` (0.5 credit) runs across eligible domains before `domain-search` (1 credit). `hunter_verifications` counts cached `/v2/email-verifier` verdicts (distinct from `domain-search` hits). Rejections remove the bad address and reopen discovery. |
| `SNOV_CLIENT_ID` / `SNOV_CLIENT_SECRET` | `50` / month | v2 async task workflow (company info, prospect search, role-matched email reveal). |

Credits are reserved **atomically before each billable HTTP call** via `public.reserve_enrichment_credit`, with per-endpoint totals reported in `summary["credits_by_endpoint"]` (counts only). A zero cap or unavailable usage ledger pauses paid discovery.

### Zoho Sheet Sync Secrets & Variables
| Name | Kind | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `ZOHO_CLIENT_ID` | Secret | — | Zoho API Console client ID |
| `ZOHO_CLIENT_SECRET` | Secret | — | Zoho API Console client secret |
| `ZOHO_REFRESH_TOKEN` | Secret | — | Scopes: `ZohoSheet.dataAPI.READ,ZohoSheet.dataAPI.UPDATE` |
| `ZOHO_WORKBOOK_ID` | Secret | — | Workbook ID from `.../sheet/open/<WORKBOOK_ID>` |
| `ZOHO_DC` | Variable | `in` | Data center: `in`, `com`, `eu`, `com.au`, `jp` |
| `ZOHO_JOBS_WORKSHEET_NAME` | Variable | `Job Outreach` | Dedicated per-job tab (created automatically if missing) |
| `ZOHO_PRIORITY_WORKSHEET_NAME` | Variable | `Priority People` | Companion deduplicated person-level queue tab (synced with `--include-priority`; must differ from the other two tabs) |
| `ZOHO_WORKSHEET_NAME` | Variable | `Contacts` | Legacy company tab — frozen/untouched by `--mode jobs` (rename to `Contacts (Legacy)` in Zoho) |

---

## Everyday Workflow: Zoho Sheet (`Job Outreach` tab)

Each live job has one row per distinct eligible work address, or one research row when no address qualifies. The first row keeps `jobs/<id>` or `jobs_sustain/<id>`. Additional rows use `/2`, `/3`, and so on. The suffix is a ranking position and can change on refresh. Use the email address for person-specific tracking. The recipient CSV deduplicates across jobs.

```text
Job Key | Live | Queue | Company | Job Title | Department | Location | Employees | Target Role | Target Email | Contact Name | Contact Title | Email Status | Confidence | Source | LinkedIn | Restricted | Review Email | Review Name | Review Title | Match Status | Evidence | Job URL | Published At | Domain | Company LinkedIn | Synced At
```

- **Evidence (Col V):** Displays headcount source breakdowns for range/conflict values (including `Headcount [conflict (<30 vs 30+): ...]` when bounds cross the routing threshold, prioritizing outliers and authoritative sources) and appends the validated URL (plus a safe concise note such as a year tag when available) for single exact sources. Raw scraped `raw_text` stays in Supabase `company_contacts.discovery.headcount_evidence` rather than Col V. Verified `department_lead` mailboxes carry `[Verified mailbox — role unconfirmed]`.
- **Queues:** `Verified` (confirmed role + provider-verified email, unrestricted) · `Check mailbox` (confirmed role + MX-only or unverified email) · `Check role` (job lead or department head in `Review Email`, sorted with `job_lead` ahead of `department_lead` and `verified` ahead of `mx_valid`/`unverified`/`unknown`; filter `Queue = Check role` + `Email Status = verified` to review verified `department_lead` contacts without claiming job-level ownership) · `Restricted` (this job or another sharing this email restricts outreach) · `Needs research` (`conflict` rows sorted first).
- **Closed / expired jobs:** Never deleted — `Live` flips to `No` via partial update (`worksheet.jsondata.set`), preserving any custom columns you add to the right of column `AA`.
- **Incremental sync:** Unchanged rows are skipped; re-syncing an unchanged board makes zero write calls.
- **Safety:** `ZOHO_JOBS_WORKSHEET_NAME`, `ZOHO_PRIORITY_WORKSHEET_NAME`, and `ZOHO_WORKSHEET_NAME` must all be distinct, and row values starting with `=`, `+`, `-`, or `@` are apostrophe-neutralized.
- **`Priority People` companion tab (`--include-priority`):** Reuses `outreach_priority.build_priority_queue()` and `PRIORITY_ZOHO_COLUMNS` (27 columns keyed by `Priority Key`) with a batched lookup of live descriptions for verified review contacts and the same `email_statuses` overlay as `Job Outreach`. Preserves human columns past column `AA`, marks removed people `Open Jobs = 0` (`Stale — no longer in live queue`) without deleting rows, and fails soft (`priority_error` records exception type only) without affecting `Job Outreach`.

---

## Supabase Schema & Recovery

Reapply `sql/contact_enrichment.sql` before running this version, including on existing installs. The first run rechecks older counts from sources that previously accepted ranges. Manual overrides are preserved.

- `public.company_contacts` — company headcount, site/Wikidata signals, `discovery` ledger (including provenance fields `headcount_evidence`, `company_linkedin_source`, and cached subdomain `mx_hosts`), and `manual_override` lock.
- `public.job_contacts` — raw JD evidence plus per-job `outreach` JSON decision (written via `public.save_job_contacts`).
- `public.enrichment_api_usage` — monthly credit ledger (reserved via `public.reserve_enrichment_credit`).
- `public.v_job_outreach_contacts` — live-only view (`security_invoker = true`, service-role only) with one row per contact, including `contact_index`, `mapped_department`, `headcount_source`, `employee_min` and `employee_max`.

If the Zoho Sheet tab is ever deleted or out of sync, the next `python zoho_sync.py --mode jobs` rebuilds it from `public.v_job_outreach_contacts`.

---

## Manual Runs

### GitHub Actions (`Actions → Contact enrichment → Run workflow`)
- **`skip_paid: false`** (default) — Run free checks plus capped Apollo/Hunter enrichment (Snov stays disabled when unconfigured), live DB writes, and Zoho `Job Outreach` sync. Set `skip_paid: true` for free-only runs; paid secrets are withheld when `skip_paid: true` or `dry_run: true` (unless `smoke_test: true`).
- **`skip_free_headcount: true` / `skip_web_discovery: true` / `skip_llm: true`** — Individually disable any of the free discovery layers (`llm_max_calls: "50"` tunes the grounded Groq budget).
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
  --priority-csv-out artifacts/priority_queue.csv \
  --priority-gaps-csv-out artifacts/priority_gaps.csv \
  --summary-out artifacts/summary.json

# Optional local HTML report (not uploaded in CI)
python enrichment_report.py \
  --csv artifacts/job_contacts.csv \
  --summary artifacts/summary.json \
  --out artifacts/outreach_report.html

# Verify or sync Zoho Sheet Job Outreach (+ optional Priority People) tab
python zoho_sync.py --mode jobs --verify
python zoho_sync.py --mode jobs --include-priority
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

## Optional GetProspect backlog pass

Set `GETPROSPECT_API_KEY` in the GitHub `api_key` environment. Enable `getprospect_backfill` on a manual full live run with the default day and domain limits, no missing-only filters and paid calls enabled. The CLI equivalent is `python contact_enrichment.py --use-paid --getprospect-backfill`. The dedicated pass uses the existing company cache and skips normal discovery and LLM calls.

The pass covers active listings even inside the refresh window. It sends eligible work emails to [Verify](https://getprospect.com/api-docs/email-verifier) and names plus company domains to [Find](https://getprospect.com/api-docs/email-finder). It checks matched mailboxes first, looks up named contacts on uncovered listings, then checks review addresses. An email verdict cannot establish job ownership. Existing manual overrides, recipient restrictions and company-size rules still apply.

Each invocation permits up to 200 verification attempts and 15 finder attempts within the remaining runtime. The caps reset per run. GetProspect bills verification against the workspace wallet and successful finds against its separate email balance. Supabase reserves each attempt in `enrichment_api_usage` before sending. Finder reservations are capped at 50 per UTC month and verification reservations at 1,250 lifetime. Attempts include misses and can exceed billed credits. The account balance can lower either cap. Keep auto top-up off and check the wallet before rerunning. Existing verdicts are reused and confirmed finder misses are skipped for the rest of the UTC calendar month. The GetProspect summary reports attempts and saved outcomes, including checks that still need role review.
