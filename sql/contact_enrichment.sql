-- Apply as one transaction before enabling the job-level writer. Existing
-- company, job and credit records are retained. No anonymous access is needed.
create table if not exists public.company_contacts (
    domain text primary key,
    company_name text not null, company_website text, source_table text,
    jobs_30d integer not null default 0, employee_count integer, headcount_source text,
    size_bucket text not null default 'unknown'
        check (size_bucket in ('startup_lt30','mid_30_300','enterprise_gt300','unknown')),
    target_role text not null default 'unknown',
    primary_name text, primary_title text, primary_email text,
    primary_email_type text not null default 'none'
        check (primary_email_type in ('founder_or_exec','hiring_manager_jd','recruiting_hr','direct_named','general_inbox','none')),
    primary_email_verified text not null default 'unknown'
        check (primary_email_verified in ('verified','mx_valid','unverified','invalid','unknown')),
    primary_linkedin_url text, company_linkedin_url text,
    alt_contacts jsonb not null default '[]', mx_valid boolean, source_provider text,
    confidence text not null default 'none' check (confidence in ('high','medium','low','none')),
    notes text, last_error text, enriched_at timestamptz, synced_to_zoho_at timestamptz,
    created_at timestamptz not null default now(), updated_at timestamptz not null default now(),
    manual_override boolean not null default false
);
alter table public.company_contacts
    add column if not exists discovery jsonb not null default '{}',
    drop constraint if exists company_contacts_target_role_check;
alter table public.company_contacts add constraint company_contacts_target_role_check
    check (target_role in ('founder','hiring_manager','hiring_manager_or_ta','unknown'));

create table if not exists public.job_contacts (
    source_table text not null, job_id bigint not null,
    domain text, contact_name text, contact_email text, contact_linkedin_url text, hiring_clue text,
    emails jsonb not null default '[]', linkedin_urls jsonb not null default '[]',
    updated_at timestamptz not null default now(), primary key (source_table,job_id)
);
-- Keep raw listing evidence separate from the selected person.
alter table public.job_contacts add column if not exists outreach jsonb;

create table if not exists public.enrichment_api_usage (
    provider text not null, month text not null, credits_used numeric not null default 0,
    monthly_limit numeric not null, last_status text, updated_at timestamptz not null default now(),
    primary key (provider,month)
);

alter table public.company_contacts enable row level security;
alter table public.job_contacts enable row level security;
alter table public.enrichment_api_usage enable row level security;
revoke all on public.company_contacts, public.job_contacts, public.enrichment_api_usage
    from public, anon, authenticated;
grant select, insert, update on public.company_contacts, public.job_contacts,
    public.enrichment_api_usage to service_role;

-- Reserve before the HTTP request. A concurrent caller cannot spend a stale balance.
create or replace function public.reserve_enrichment_credit(
    p_provider text, p_month text, p_limit numeric, p_cost numeric
) returns numeric language plpgsql security invoker set search_path = '' as $$
declare
    total numeric;
begin
    if p_provider not in ('apollo','hunter','snov')
       or p_month <> to_char(now() at time zone 'utc', 'YYYY-MM')
       or p_cost not in (0.5, 1) or p_limit < p_cost or p_limit >= 'Infinity'::numeric then
        return -1;
    end if;
    insert into public.enrichment_api_usage as usage
        (provider,month,credits_used,monthly_limit,last_status)
    values (p_provider,p_month,p_cost,p_limit,'reserved')
    on conflict (provider,month) do update
        set credits_used = usage.credits_used + p_cost,
            monthly_limit = p_limit, last_status = 'reserved', updated_at = now()
        where usage.credits_used + p_cost <= p_limit
    returning credits_used into total;
    return coalesce(total, -1);
end $$;

-- The same batch can be retried after an ambiguous network failure. Don't
-- churn timestamps (or erase a later decision) on an unchanged replay.
create or replace function public.save_job_contacts(p_rows jsonb)
returns integer language plpgsql security invoker set search_path = '' as $$
declare
    changed integer;
begin
    insert into public.job_contacts as saved
        (source_table,job_id,domain,contact_name,contact_email,contact_linkedin_url,
         hiring_clue,emails,linkedin_urls,outreach,updated_at)
    select r.source_table,r.job_id,r.domain,r.contact_name,r.contact_email,r.contact_linkedin_url,
           r.hiring_clue,coalesce(r.emails,'[]'),coalesce(r.linkedin_urls,'[]'),
           r.outreach,coalesce(r.updated_at,now())
    from jsonb_populate_recordset(null::public.job_contacts, p_rows) as r
    join public.jobs_uploadable_wp w using (source_table,job_id)
    where w.id = (r.outreach->>'listing_id')::bigint and w.is_synced
    on conflict (source_table,job_id) do update set
        domain = excluded.domain, contact_name = excluded.contact_name,
        contact_email = excluded.contact_email, contact_linkedin_url = excluded.contact_linkedin_url,
        hiring_clue = excluded.hiring_clue, emails = excluded.emails,
        linkedin_urls = excluded.linkedin_urls, outreach = excluded.outreach,
        updated_at = excluded.updated_at
    where saved.updated_at <= excluded.updated_at and
        (saved.domain,saved.contact_name,saved.contact_email,saved.contact_linkedin_url,
         saved.hiring_clue,saved.emails,saved.linkedin_urls,saved.outreach)
        is distinct from
        (excluded.domain,excluded.contact_name,excluded.contact_email,excluded.contact_linkedin_url,
         excluded.hiring_clue,excluded.emails,excluded.linkedin_urls,excluded.outreach);
    get diagnostics changed = row_count;
    return changed;
end $$;

revoke all on function public.reserve_enrichment_credit(text,text,numeric,numeric),
    public.save_job_contacts(jsonb) from public, anon, authenticated;
grant execute on function public.reserve_enrichment_credit(text,text,numeric,numeric),
    public.save_job_contacts(jsonb) to service_role;

-- Preserve the v2 column names and types. All identity fields come from ONE
-- decision on this exact posting. Unprocessed or changed jobs stay visible.
create or replace view public.v_job_outreach_contacts with (security_invoker = true) as
with live as (
    select w.*, lower(regexp_replace(regexp_replace(coalesce(w.company_website,''),
        '^https?://(www\.)?', '', 'i'), '[:/?#].*$', '')) as domain
    from public.jobs_uploadable_wp w
    where w.is_synced and (w.expiry_date is null or w.expiry_date >= (now() at time zone 'utc')::date)
        and (w.published_at is null or w.published_at <= (now() at time zone 'utc')::date)
), resolved as (
    select w.*, c.employee_count, c.company_linkedin_url, c.enriched_at, j.hiring_clue,
        case when c.employee_count between 1 and 29 then 'founder'
             when c.employee_count >= 30 then 'hiring_manager' else 'unknown' end as role,
        case when j.domain is not distinct from c.domain and w.id = (j.outreach->>'listing_id')::bigint
               and c.updated_at is not distinct from (j.outreach->>'company_updated_at')::timestamptz
             then j.outreach end as result
    from live w
    left join public.company_contacts c on c.domain = w.domain
    left join public.job_contacts j on j.source_table = w.source_table and j.job_id = w.job_id
), checked as (
    select *, role <> 'unknown' and role = result->>'target_role'
        and result->>'match_status' = 'matched'
        and result->>'primary_email_verified' in ('verified','mx_valid')
        and nullif(result->>'primary_email','') is not null as matched
    from resolved
)
select source_table,job_id,published_at,company_name,domain,title,department,location,job_url,employee_count,
    case when role='founder' then 'startup_lt30' when employee_count between 30 and 300 then 'mid_30_300'
         when employee_count>300 then 'enterprise_gt300' else 'unknown' end as size_bucket,
    role as target_role,
    case when matched then result->>'primary_email' end as best_email,
    case when matched then result->>'source_provider' else 'none' end as best_email_source,
    case when matched then result->>'primary_name' end as best_contact_name,
    case when matched then result->>'primary_title' end as best_contact_title,
    case when matched then result->>'primary_linkedin_url' end as best_linkedin_url,
    company_linkedin_url,
    case when matched then result->>'primary_email_verified' else 'unknown' end as email_status,
    case when matched then result->>'confidence' else 'none' end as confidence,
    hiring_clue,enriched_at,
    coalesce(result->>'match_status','pending') as match_status, result->>'match_evidence' as match_evidence,
    result->>'review_email' as review_email,
    coalesce((result->>'restricted')::boolean,false) as outreach_restricted,
    case when not matched and nullif(result->>'review_email','') is not null then result->>'primary_name' end as review_name,
    case when not matched and nullif(result->>'review_email','') is not null then result->>'primary_title' end as review_title
from checked;
revoke all on public.v_job_outreach_contacts from public, anon, authenticated;
grant select on public.v_job_outreach_contacts to service_role;
