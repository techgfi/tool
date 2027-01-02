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

-- Parse ISO-8601 timestamps with explicit timezone offset without throwing (PG15-safe).
create or replace function public.safe_timestamptz(p_value text)
returns timestamptz language plpgsql stable security invoker set search_path = '' as $$
begin
    if p_value is null
       or p_value !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|z|[+-][0-9]{2}(:?[0-9]{2})?)$' then
        return null;
    end if;
    return p_value::timestamptz;
exception when invalid_text_representation or invalid_datetime_format
               or datetime_field_overflow or invalid_time_zone_displacement_value then
    return null;
end $$;

-- Reserve before the HTTP request. A concurrent caller cannot spend a stale balance.
create or replace function public.reserve_enrichment_credit(
    p_provider text, p_month text, p_limit numeric, p_cost numeric
) returns numeric language plpgsql security invoker set search_path = '' as $$
declare
    total numeric;
    expected_period text;
begin
    if p_provider is null or p_month is null or p_limit is null or p_cost is null
       or p_limit = 'NaN'::numeric or p_cost = 'NaN'::numeric
       or p_limit >= 'Infinity'::numeric or p_cost >= 'Infinity'::numeric
       or p_cost <= 0 or p_limit < p_cost then
        return -1;
    end if;

    if p_provider in ('apollo','hunter','snov') then
        expected_period := to_char(now() at time zone 'utc', 'YYYY-MM');
        if p_cost not in (0.5, 1) then
            return -1;
        end if;
    elsif p_provider in ('tinysearch','tinyfetch') then
        expected_period := to_char(now() at time zone 'utc', 'YYYY-MM-DD');
        if p_cost > 10 then
            return -1;
        end if;
    elsif p_provider = 'getprospect_verify' then
        expected_period := 'lifetime';
        if p_cost > 10 then
            return -1;
        end if;
    elsif p_provider in (
        'tavily','brightdata','exa','firecrawl',
        'getprospect_find','datagma','minelead','enrow'
    ) then
        expected_period := to_char(now() at time zone 'utc', 'YYYY-MM');
        if p_cost > 10 then
            return -1;
        end if;
    else
        return -1;
    end if;

    if p_month <> expected_period then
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
-- Skip malformed elements and dedupe (source_table, job_id) so one bad row
-- cannot abort the entire batch.
create or replace function public.save_job_contacts(p_rows jsonb)
returns integer language plpgsql security invoker set search_path = '' as $$
declare
    changed integer;
begin
    if p_rows is null or jsonb_typeof(p_rows) <> 'array' then
        return 0;
    end if;
    with items as materialized (
        select e.elem, e.ord
        from jsonb_array_elements(p_rows) with ordinality as e(elem, ord)
        where jsonb_typeof(e.elem) = 'object'
          and jsonb_typeof(e.elem->'outreach') = 'object'
          and (e.elem->'outreach'->>'listing_id') ~ '^[0-9]{1,18}$'
          and jsonb_typeof(e.elem->'source_table') = 'string'
          and jsonb_typeof(e.elem->'job_id') in ('number', 'string')
          and (e.elem->>'job_id') ~ '^[0-9]{1,18}$'
          and (e.elem->'emails' is null or jsonb_typeof(e.elem->'emails') in ('null', 'array'))
          and (e.elem->'linkedin_urls' is null or jsonb_typeof(e.elem->'linkedin_urls') in ('null', 'array'))
          and (e.elem->>'updated_at' is null or public.safe_timestamptz(e.elem->>'updated_at') is not null)
    ), parsed as (
        select r.source_table, r.job_id, r.domain, r.contact_name, r.contact_email,
               r.contact_linkedin_url, r.hiring_clue,
               coalesce(r.emails, '[]'::jsonb) as emails,
               coalesce(r.linkedin_urls, '[]'::jsonb) as linkedin_urls,
               r.outreach, coalesce(r.updated_at, now()) as updated_at, i.ord
        from items i
        cross join lateral jsonb_populate_record(null::public.job_contacts, i.elem) as r
    ), deduped as (
        select distinct on (p.source_table, p.job_id)
               p.source_table, p.job_id, p.domain, p.contact_name, p.contact_email,
               p.contact_linkedin_url, p.hiring_clue, p.emails, p.linkedin_urls,
               p.outreach, p.updated_at
        from parsed p
        order by p.source_table, p.job_id, p.updated_at desc, p.ord desc
    )
    insert into public.job_contacts as saved
        (source_table,job_id,domain,contact_name,contact_email,contact_linkedin_url,
         hiring_clue,emails,linkedin_urls,outreach,updated_at)
    select d.source_table,d.job_id,d.domain,d.contact_name,d.contact_email,d.contact_linkedin_url,
           d.hiring_clue,d.emails,d.linkedin_urls,d.outreach,d.updated_at
    from deduped d
    join public.jobs_uploadable_wp w using (source_table,job_id)
    where w.id = (case when (d.outreach->>'listing_id') ~ '^[0-9]{1,18}$'
                       then (d.outreach->>'listing_id')::bigint end)
      and w.is_synced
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

revoke all on function public.safe_timestamptz(text),
    public.reserve_enrichment_credit(text,text,numeric,numeric),
    public.save_job_contacts(jsonb) from public, anon, authenticated;
grant execute on function public.safe_timestamptz(text),
    public.reserve_enrichment_credit(text,text,numeric,numeric),
    public.save_job_contacts(jsonb) to service_role;

-- Preserve the v2 column names and types. All identity fields come from ONE
-- decision on this exact posting. Unprocessed or changed jobs stay visible.
create or replace view public.v_job_outreach_contacts with (security_invoker = true) as
with normalized as (
    select w.*,
        regexp_replace(coalesce(w.company_website, ''), '^[[:space:]]+|[[:space:]]+$', '', 'g') as site_trimmed
    from public.jobs_uploadable_wp w
    where w.is_synced and (w.expiry_date is null or w.expiry_date >= (now() at time zone 'utc')::date)
        and (w.published_at is null or w.published_at <= (now() at time zone 'utc')::date)
), parsed_host as (
    select n.*,
        case when n.site_trimmed ~* '^https?://'
              and n.site_trimmed !~ '[[:cntrl:]]'
              and position(E'\\' in n.site_trimmed) = 0
             then regexp_replace(
                      rtrim(
                          lower(
                              regexp_replace(
                                  regexp_replace(
                                      regexp_replace(
                                          regexp_replace(n.site_trimmed, '^https?://', '', 'i'),
                                          '[/?#].*$', ''
                                      ),
                                      '^.*@', ''
                                  ),
                                  ':.*$', ''
                              )
                          ),
                          '.'
                      ),
                      '^www\.', ''
                  )
             else '' end as raw_domain
    from normalized n
), live as (
    select p.*,
        case when position('.' in p.raw_domain) > 0
              and left(p.raw_domain, 1) <> '.'
              and position('..' in p.raw_domain) = 0
             then p.raw_domain else '' end as domain
    from parsed_host p
), sizes as (
    select c.*,
        case when not c.manual_override and c.employee_count is null
                  and c.headcount_source in ('site_range','listing_range','reported_range')
                  and c.discovery->>'employee_min' ~ '^[1-9][0-9]{0,6}$'
             then (c.discovery->>'employee_min')::integer end as employee_min,
        case when not c.manual_override and c.employee_count is null
                  and c.headcount_source in ('site_range','listing_range','reported_range')
                  and c.discovery->>'employee_max' ~ '^[1-9][0-9]{0,6}$'
             then (c.discovery->>'employee_max')::integer end as employee_max
    from public.company_contacts c
), resolved as (
    select w.*, c.employee_min, c.employee_max, c.headcount_source, c.employee_count, c.company_linkedin_url, c.enriched_at, j.hiring_clue,
        case when c.employee_count between 1 and 29 then 'founder'
             when c.employee_count between 30 and 5000000 then 'hiring_manager'
             when c.employee_min <= c.employee_max and c.employee_max < 30 then 'founder'
             when c.employee_min >= 30 and c.employee_max between c.employee_min and 5000000 then 'hiring_manager'
             else 'unknown' end as role,
        case when jsonb_typeof(j.outreach) = 'object'
              and w.id = (case when (j.outreach->>'listing_id') ~ '^[0-9]{1,18}$'
                               then (j.outreach->>'listing_id')::bigint end)
             then j.outreach end as listing_result,
        case when jsonb_typeof(j.outreach) = 'object'
              and j.domain is not distinct from c.domain
              and w.id = (case when (j.outreach->>'listing_id') ~ '^[0-9]{1,18}$'
                               then (j.outreach->>'listing_id')::bigint end)
              and (
                  (c.updated_at is null and j.outreach->>'company_updated_at' is null)
                  or c.updated_at = public.safe_timestamptz(j.outreach->>'company_updated_at')
              )
             then j.outreach end as decision
    from live w
    left join sizes c on c.domain = w.domain
    left join public.job_contacts j on j.source_table = w.source_table and j.job_id = w.job_id
), expanded as (
    select r.*, contact.result, contact.contact_index
    from resolved r
    cross join lateral jsonb_array_elements(
        jsonb_build_array(r.decision - 'additional_contacts') ||
        case when jsonb_typeof(r.decision->'additional_contacts') = 'array'
             then r.decision->'additional_contacts' else '[]'::jsonb end
    ) with ordinality as contact(result, contact_index)
), checked as (
    select *,
        coalesce(role <> 'unknown' and role = result->>'target_role', false) as role_ok,
        coalesce(
            role = 'unknown'
            and result->>'match_status' = 'missing_headcount'
            and result->>'source_provider' in ('jd_direct', 'llm_jd')
            and nullif(result->>'review_email', '') is not null,
            false
        ) as unknown_hc_review_ok,
        coalesce(role <> 'unknown' and role = result->>'target_role'
            and result->>'match_status' = 'matched'
            and result->>'primary_email_verified' in ('verified','mx_valid')
            and nullif(result->>'primary_email','') is not null, false) as matched
    from expanded
)
select source_table,job_id,published_at,company_name,domain,title,department,location,job_url,employee_count,
    case when role='founder' then 'startup_lt30' when employee_count between 30 and 300 then 'mid_30_300'
         when employee_count between 301 and 5000000 then 'enterprise_gt300'
         when role='hiring_manager' and employee_max <= 300 then 'mid_30_300'
         when role='hiring_manager' and employee_min >= 300 and employee_max > 300 then 'enterprise_gt300'
         else 'unknown' end as size_bucket,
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
    case when role_ok or unknown_hc_review_ok then result->>'review_email' end as review_email,
    case when lower(listing_result->>'restricted') in ('true','false')
         then (listing_result->>'restricted')::boolean else false end as outreach_restricted,
    case when (role_ok or unknown_hc_review_ok) and not matched and nullif(result->>'review_email','') is not null then result->>'primary_name' end as review_name,
    case when (role_ok or unknown_hc_review_ok) and not matched and nullif(result->>'review_email','') is not null then result->>'primary_title' end as review_title,
    contact_index, decision->>'department' as mapped_department, headcount_source, employee_min, employee_max
from checked;
revoke all on public.v_job_outreach_contacts from public, anon, authenticated;
grant select on public.v_job_outreach_contacts to service_role;
