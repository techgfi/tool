# Publication quality and rollout

## Changes active after merging

The regular and sustainability workflows share one publishing slot. Each loads its
deduplication index after the previous writer finishes. Keep both workflows in
that group. Standalone concurrent invocations outside GitHub Actions do not share
this lock. Zoho and SmartRecruiters keys include the employer and requisition ID
so a title slug change does not create a new job. Within each page, employers
take turns without changing the pagination cursor.

Both Zoho paths read the crawlable listing body and its labeled summary. Regular
discovery revisits up to ten live Zoho IDs with missing dates after normal
enrichment. Only a valid employer date is written. The 90-day policy still applies.
Experience inference uses the original description when all structured fields are
blank. Conflicting ranges stay blank. A range ending in + has no hard maximum.

Run `python daily_publications.py` from an authenticated checkout. The daily
target of ten uses newly inserted records with a recognizable Zoho listing or
SmartRecruiters apply control. It does not count every insert as verified.
Other sites, blocked pages and checks beyond the two-minute lookup budget are
unverified. The report is a lower bound, not proof that an application submitted
successfully. Historical logs without these counters show incomplete evidence.

## Existing inventory

No migration is required to publish new jobs. Inventory changes are separate.
Use a staging database and WordPress staging site first.

1. Run `sql/publication_reviews.sql` in Supabase. The reviews table is restricted
   to the service role. Keep the existing sync plugin active and install
   `wordpress/gfi-publication-reviews.php` as an MU plugin. Check that the
   existing sync headers use the service key and WP Job Manager registers the
   expired status. Test a single listing on staging before enabling production.
2. Use **Check published job quality** on main. Leave automatic and apply off.
   Select repairs for a preview including historical fixes. Alternatively run
   `python maintenance.py --repairs` with the workflow dependencies, SUPABASE_URL
   and a service-role SUPABASE_KEY. Logs identify publication IDs and changed
   fields. Preview assumes a first observation and does not require the migration.
3. Review the affected rows and take a database backup. Apply without repairs to
   start observing closures. A second explicit Zoho closure on the same URL
   12–72 hours later expires the publication. A challenge, blank page, transport
   error or changed URL cannot confirm closure. Other ATS providers are outside
   the automatic retirement scope. Missing board IDs alone never expire jobs.
4. For one-time bulk fixes, enable both repairs and apply. This can expire a
   later copy of an identical Zoho or SmartRecruiters URL with a retained
   original, or an unrelated vehicle-finance sustainability job. Repairs also
   cover empty experience fields, security analyst categorization and recognized
   four-section legacy descriptions. Ambiguous descriptions are logged for review.
   Original values are retained. Each publication can receive one repair event.
   Review unresolved fields separately. No source jobs are deleted.
5. Deploy the existing Cloudflare scheduler after the workflow lands on main.
   Set the **repository variable** JOB_QUALITY_ENABLED to true to enable daily
   18:30 IST closure checks. Automatic runs never request bulk fixes.

The database transaction writes the review and updates the publication together.
The WP companion polls 25 pending changes hourly, checks publication ID, source,
job ID, URL and old values, then updates only matched published listings. It never
creates posts or sends a listing back through the initial import path. Renewed,
manually edited and mismatched listings need inspection. Check WP logs and run

```sql
select publication_id, action, checked_at
from public.publication_reviews
where action <> 'suspect' and delivered_at is null
order by checked_at;
```

To pause, disable the repository variable, stop any active maintenance run and
disable the companion. Before reversing a change, compare the record with
`changes` and the stored `before_values`. Restore only matching fields, and
verify the employer has reopened the position before changing an expired post
back to published. Preserve the review history while reconciling both systems.

### Repeat polls

Apply `sql/adaptive_polling.sql` before deploying the scrapers. The view considers
the last 30 days of job intake separately for each ATS and Sustainability board.
For daily boards with no intake, ten distinct observation days or three consecutive
failures across a history of at least two days defer a repeat poll for 12 hours,
until UTC midnight at the latest. An inserted job clears the hold immediately.
Weekly and paused settings retain their existing behavior. If the view is
unavailable the scraper follows the configured schedule. Inspect current holds
with `select * from public.board_poll_holds`. No hold changes job status or expiry.
