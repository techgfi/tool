# Jobs-scraping-tool

## Level 5 publishing

The regular and sustainability workflows read active jobs published in the last
90 days with more than 50 description words. Sustainability also checks for
India locations. Both workflows insert missing (job_id, source_table) pairs
into jobs_uploadable_wp. A rerun scans newest IDs first and leaves existing
slugs and WordPress sync flags alone. Each workflow also removes its own
listings older than 90 days.

Set SUPABASE_URL and SUPABASE_KEY in the api_key GitHub environment. API_KEY1
through API_KEY6 are optional Groq credentials. A 401 removes that credential
for the run. If generation fails, the publisher formats the employer's text
locally and reports the fallback count. These listings stay as published when
Groq recovers. Replace rejected keys in the environment to restore AI formatting
for future jobs.

Run `python -m unittest discover -s tests` with the project dependencies
installed. Tests use simulated HTTP responses and do not publish listings.
The two Level 5 workflows perform real writes. After deployment, check the
inserted, already_present and rejected counts. Failed reads and rejected rows
fail the workflow. Rerun after resolving the error to pick up missing rows.

Retention warning: deleting an expired listing currently cascades to linked
job_seeker_activity rows in Supabase. Review that foreign key before changing
the retention period or running cleanup manually.
