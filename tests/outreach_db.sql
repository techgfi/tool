-- Run only in a clean test database, as a role that can create test roles.
\set ON_ERROR_STOP on
begin;
do $$
begin
  if not exists (select from pg_roles where rolname = 'anon') then create role anon; end if;
  if not exists (select from pg_roles where rolname = 'authenticated') then create role authenticated; end if;
  if not exists (select from pg_roles where rolname = 'service_role') then create role service_role bypassrls; end if;
end $$;
create table public.jobs_uploadable_wp (
    source_table varchar not null, job_id bigint not null, id bigint generated always as identity,
    title varchar, company_name varchar, company_website varchar, published_at date,
    department varchar, location varchar, job_url varchar, expiry_date date, is_synced boolean,
    primary key (job_id, source_table)
);
grant select, update on public.jobs_uploadable_wp to service_role;
\ir ../sql/contact_enrichment.sql
-- A deployment over existing v2 tables and view must be safe to repeat.
\ir ../sql/contact_enrichment.sql
insert into public.jobs_uploadable_wp(source_table,job_id,published_at,is_synced,expiry_date)
values ('jobs', 1, current_date - 50, true, current_date), ('jobs_sustain', 1, current_date, true, null),
       ('jobs', 2, current_date, false, null), ('jobs', 3, current_date, true, current_date - 1),
       ('jobs', 4, current_date + 1, true, null);
set local role service_role;
insert into public.company_contacts(domain,company_name,employee_count,target_role,primary_email,updated_at)
values ('power.test','Power',40,'hiring_manager_or_ta','recruiter@power.test','2026-12-12T00:00:00Z');
update public.jobs_uploadable_wp set company_website='https://www.power.test';
do $$
declare
  changes int;
  payload jsonb := '[
    {"source_table":"jobs","job_id":1,"domain":"power.test","contact_email":"recruiter@power.test",
     "outreach":{"listing_id":1,"company_updated_at":"2026-12-12T00:00:00Z","target_role":"hiring_manager",
     "match_status":"matched","primary_email":"sam@power.test","primary_name":"Sam Sen","primary_title":"Hiring Manager",
     "source_provider":"jd_direct","primary_email_verified":"mx_valid","confidence":"medium","restricted":true}},
    {"source_table":"jobs_sustain","job_id":1,"domain":"power.test","outreach":{"listing_id":2,
     "company_updated_at":"2026-12-12T00:00:00Z","target_role":"hiring_manager",
     "match_status":"department_lead","primary_name":"Lee Roy","primary_title":"Head of Sales","review_email":"lee@power.test"}}]';
  m text := to_char(now() at time zone 'utc','YYYY-MM');
begin
  assert not has_table_privilege('anon','public.v_job_outreach_contacts','select');
  assert not has_table_privilege('authenticated','public.job_contacts','select');
  assert not has_function_privilege('anon','public.reserve_enrichment_credit(text,text,numeric,numeric)','execute');
  assert public.reserve_enrichment_credit('hunter',m,1.5,1) = 1;
  assert public.reserve_enrichment_credit('hunter',m,1.5,1) = -1;
  assert public.reserve_enrichment_credit('hunter',m,1.5,0.5) = 1.5;
  assert (select credits_used from public.enrichment_api_usage where provider='hunter') = 1.5;

  changes := public.save_job_contacts(payload);
  assert changes = 2;
  assert public.save_job_contacts(payload) = 0;
  assert (select count(*) from public.v_job_outreach_contacts) = 2;
  assert (select count(best_email) from public.v_job_outreach_contacts) = 1;
  assert (select best_email='sam@power.test' and best_contact_name='Sam Sen' and outreach_restricted
          from public.v_job_outreach_contacts where source_table='jobs');
  assert (select best_email is null and best_contact_name is null and review_email='lee@power.test'
          and review_name='Lee Roy' and review_title='Head of Sales'
          from public.v_job_outreach_contacts where source_table='jobs_sustain');
  -- Edits and manual locks invalidate old matches before the next batch.
  update public.company_contacts set manual_override=true, updated_at=now();
  assert (select count(best_email) from public.v_job_outreach_contacts) = 0;
end $$;
rollback;
