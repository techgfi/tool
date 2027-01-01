-- Run read-only in Supabase. Group by board, including those with zero output.
-- Intake covers 30 days by creation time. Current inventory uses employer dates.
-- Alert candidates are eligible listings right now, not sends or actual matches.
WITH boards AS (
 SELECT 'jobs' src,a.id::text board,c.name employer,a.ats_name ats,a.poll_frequency freq
 FROM ats_website a JOIN companies c ON c.id=a.company_id
 UNION ALL
 SELECT 'jobs_sustain',id::text,company_name,ats_detected,poll_frequency FROM companies_sustain
), intake AS (
 SELECT 'jobs' src,s.ats_website_id::text board,j.id job_id,j.created_at,j.publish_skip_reason
 FROM jobs j JOIN scrapes s ON j.scrape_id=s.id
 UNION ALL
 SELECT 'jobs_sustain',company_sustain_id::text,id,created_at,publish_skip_reason FROM jobs_sustain
), inventory AS (
 SELECT w.*,d.id IS NOT NULL eligible,
 EXISTS (SELECT FROM v_job_outreach_contacts v WHERE v.source_table=w.source_table
   AND v.job_id=w.job_id AND v.best_email IS NOT NULL AND NOT v.outreach_restricted) contact
 FROM jobs_uploadable_wp w LEFT JOIN gfi_daily_candidates d ON w.id=d.id
 WHERE w.published_at BETWEEN current_date-90 AND current_date
 AND (w.expiry_date IS NULL OR w.expiry_date>=current_date)
)
SELECT b.*,count(*) FILTER (WHERE i.created_at>=now()-interval '30 days') intake_30d,
 count(*) FILTER (WHERE i.created_at>=now()-interval '30 days' AND i.publish_skip_reason IS NOT NULL) skipped_30d,
 count(w.id) current_inventory,count(*) FILTER (WHERE w.is_synced) synced,
 count(distinct w.department) FILTER (WHERE w.is_synced) departments,
 count(*) FILTER (WHERE w.is_synced AND w.published_at>=current_date-7) fresh_synced,
 count(*) FILTER (WHERE w.eligible) alert_candidates,
 count(*) FILTER (WHERE w.contact) jobs_with_contact,
 count(*) FILTER (WHERE w.is_synced AND w.min_ex IS NULL AND w.max_ex IS NULL) missing_experience
FROM boards b LEFT JOIN intake i USING(src,board)
LEFT JOIN inventory w ON w.source_table=i.src AND w.job_id=i.job_id
GROUP BY b.src,b.board,b.employer,b.ats,b.freq
ORDER BY alert_candidates DESC,fresh_synced DESC,synced DESC,intake_30d DESC,b.employer;
