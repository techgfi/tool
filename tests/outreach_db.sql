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
-- Extra rows for bounds, domain parity, malformed JSONB, stale replay, and dedupe tests.
insert into public.jobs_uploadable_wp(source_table,job_id,published_at,is_synced,expiry_date,company_website)
values ('jobs', 10, current_date, true, null, E'  HTTPS://WWW.Power.TEST.:8443/careers?x=1#y  '),
       ('jobs', 11, current_date, true, null, 'https://evil.test@www.power.test./jobs'),
       ('jobs', 12, current_date, true, null, 'power.test'),
       ('jobs', 13, current_date, true, null, 'ftp://power.test'),
       ('jobs', 14, current_date, true, null, '=1+1'),
       ('jobs', 15, current_date, true, null, E'https://power.test\\evil'),
       ('jobs', 16, current_date, true, null, E'https://power.test\t/evil'),
       ('jobs', 17, current_date, true, null, 'https://localhost/jobs'),
       ('jobs', 18, current_date, true, null, 'https://..power.test/'),
       ('jobs', 19, current_date, true, null, null),
       ('jobs', 20, current_date, true, null, 'https://huge.test'),
       ('jobs', 21, current_date, true, null, 'https://cap.test'),
       ('jobs', 22, current_date, true, null, 'https://zero.test'),
       ('jobs', 23, current_date, true, null, 'https://power.test'),
       ('jobs', 24, current_date, true, null, 'https://power.test'),
       ('jobs', 25, current_date, true, null, 'https://power.test');
set local role service_role;
insert into public.company_contacts(domain,company_name,employee_count,target_role,primary_email,updated_at)
values ('power.test','Power',40,'hiring_manager_or_ta','recruiter@power.test','2026-12-12T00:00:00Z'),
       ('huge.test','Huge',5000001,'hiring_manager','hr@huge.test','2026-12-12T00:00:00Z'),
       ('cap.test','Cap',5000000,'hiring_manager','hr@cap.test','2026-12-12T00:00:00Z'),
       ('zero.test','Zero',0,'founder','founder@zero.test','2026-12-12T00:00:00Z');
update public.jobs_uploadable_wp set company_website='https://www.power.test' where job_id in (1,2,3,4);
do $$
declare
  changes int;
  id_10 bigint;
  id_20 bigint;
  id_21 bigint;
  id_22 bigint;
  id_23 bigint;
  id_24 bigint;
  id_25 bigint;
  payload jsonb := '[
    {"source_table":"jobs","job_id":1,"domain":"power.test","contact_email":"recruiter@power.test",
     "outreach":{"listing_id":1,"company_updated_at":"2026-12-12T00:00:00Z","target_role":"hiring_manager",
     "match_status":"matched","primary_email":"sam@power.test","primary_name":"Sam Sen","primary_title":"Hiring Manager",
     "source_provider":"jd_direct","primary_email_verified":"mx_valid","confidence":"medium","restricted":true}},
    {"source_table":"jobs_sustain","job_id":1,"domain":"power.test","outreach":{"listing_id":2,
     "company_updated_at":"2026-12-12T00:00:00Z","target_role":"hiring_manager",
     "match_status":"department_lead","primary_name":"Lee Roy","primary_title":"Head of Sales","review_email":"lee@power.test"}}]';
  mixed_batch jsonb;
  m text := to_char(now() at time zone 'utc','YYYY-MM');
begin
  select id into id_10 from public.jobs_uploadable_wp where source_table='jobs' and job_id=10;
  select id into id_20 from public.jobs_uploadable_wp where source_table='jobs' and job_id=20;
  select id into id_21 from public.jobs_uploadable_wp where source_table='jobs' and job_id=21;
  select id into id_22 from public.jobs_uploadable_wp where source_table='jobs' and job_id=22;
  select id into id_23 from public.jobs_uploadable_wp where source_table='jobs' and job_id=23;
  select id into id_24 from public.jobs_uploadable_wp where source_table='jobs' and job_id=24;
  select id into id_25 from public.jobs_uploadable_wp where source_table='jobs' and job_id=25;

  assert not has_table_privilege('anon','public.v_job_outreach_contacts','select');
  assert not has_table_privilege('authenticated','public.job_contacts','select');
  assert not has_function_privilege('anon','public.reserve_enrichment_credit(text,text,numeric,numeric)','execute');
  assert not has_function_privilege('anon','public.save_job_contacts(jsonb)','execute');
  assert not has_function_privilege('anon','public.safe_timestamptz(text)','execute');
  assert not has_function_privilege('authenticated','public.safe_timestamptz(text)','execute');

  assert public.safe_timestamptz('2026-12-12T00:00:00Z') is not null;
  assert public.safe_timestamptz('2026-12-28 14:58:54.49157+00') is not null;
  assert public.safe_timestamptz('2026-12-12 00:00:00+05:30') is not null;
  assert public.safe_timestamptz('2026-12-12T00:00:00.123-04') is not null;
  assert public.safe_timestamptz(null) is null;
  assert public.safe_timestamptz('') is null;
  assert public.safe_timestamptz('not-a-date') is null;
  assert public.safe_timestamptz('2026-02-30T00:00:00Z') is null;
  assert public.safe_timestamptz('2026-12-12T00:00:00+25:00') is null;
  assert public.safe_timestamptz('now') is null;
  assert public.safe_timestamptz('infinity') is null;
  assert public.safe_timestamptz('2026-12-12T00:00:00') is null;

  assert public.reserve_enrichment_credit('hunter',m,1.5,1) = 1;
  assert public.reserve_enrichment_credit('hunter',m,1.5,1) = -1;
  assert public.reserve_enrichment_credit('hunter',m,1.5,0.5) = 1.5;
  assert (select credits_used from public.enrichment_api_usage where provider='hunter') = 1.5;
  assert public.reserve_enrichment_credit(null,m,10,1) = -1;
  assert public.reserve_enrichment_credit('hunter',null,10,1) = -1;
  assert public.reserve_enrichment_credit('hunter',m,null,1) = -1;
  assert public.reserve_enrichment_credit('hunter',m,10,null) = -1;
  assert public.reserve_enrichment_credit('other',m,10,1) = -1;
  assert public.reserve_enrichment_credit('hunter','2020-01',10,1) = -1;
  assert public.reserve_enrichment_credit('hunter',m,10,2) = -1;
  assert public.reserve_enrichment_credit('hunter',m,10,0) = -1;
  assert public.reserve_enrichment_credit('hunter',m,'NaN'::numeric,1) = -1;
  assert public.reserve_enrichment_credit('hunter',m,10,'NaN'::numeric) = -1;
  assert public.reserve_enrichment_credit('hunter',m,'Infinity'::numeric,1) = -1;
  assert public.reserve_enrichment_credit('hunter',m,'-Infinity'::numeric,1) = -1;

  changes := public.save_job_contacts(payload);
  assert changes = 2;
  assert public.save_job_contacts(payload) = 0;
  assert public.save_job_contacts(null) = 0;
  assert public.save_job_contacts('{}'::jsonb) = 0;

  assert (select count(*) from public.v_job_outreach_contacts where job_id=1) = 2;
  assert (select count(best_email) from public.v_job_outreach_contacts) = 1;
  assert (select best_email='sam@power.test' and best_contact_name='Sam Sen' and outreach_restricted
          from public.v_job_outreach_contacts where source_table='jobs' and job_id=1);
  assert (select best_email is null and best_contact_name is null and review_email='lee@power.test'
          and review_name='Lee Roy' and review_title='Head of Sales'
          from public.v_job_outreach_contacts where source_table='jobs_sustain' and job_id=1);

  -- Domain normalization parity in v_job_outreach_contacts.
  assert (select domain='power.test' from public.v_job_outreach_contacts where job_id=10);
  assert (select domain='power.test' from public.v_job_outreach_contacts where job_id=11);
  assert (select domain='' from public.v_job_outreach_contacts where job_id=12);
  assert (select domain='' from public.v_job_outreach_contacts where job_id=13);
  assert (select domain='' from public.v_job_outreach_contacts where job_id=14);
  assert (select domain='' from public.v_job_outreach_contacts where job_id=15);
  assert (select domain='' from public.v_job_outreach_contacts where job_id=16);
  assert (select domain='' from public.v_job_outreach_contacts where job_id=17);
  assert (select domain='' from public.v_job_outreach_contacts where job_id=18);
  assert (select domain='' from public.v_job_outreach_contacts where job_id=19);

  -- Mixed batch: malformed elements, bad casts, JSON null arrays, and duplicates must not abort siblings.
  mixed_batch := jsonb_build_array(
    123,
    '"oops"'::jsonb,
    jsonb_build_object('source_table','jobs','job_id',23,'domain','power.test','outreach','not-an-object'),
    jsonb_build_object('source_table','jobs','job_id',23,'domain','power.test','outreach',jsonb_build_object('listing_id','bad')),
    jsonb_build_object('source_table','jobs','job_id',23,'domain','power.test','outreach',jsonb_build_object('listing_id','99999999999999999999')),
    jsonb_build_object('source_table','jobs','job_id','bad','domain','power.test','outreach',jsonb_build_object('listing_id',id_23)),
    jsonb_build_object('source_table','jobs','job_id',23,'domain','power.test','emails',jsonb_build_object('bad',1),'outreach',jsonb_build_object('listing_id',id_23)),
    jsonb_build_object('source_table','jobs','job_id',23,'domain','power.test','updated_at','bad-ts','outreach',jsonb_build_object('listing_id',id_23)),
    jsonb_build_object('source_table','jobs','job_id',10,'domain','power.test','emails',null,'linkedin_urls',null,'updated_at','2026-12-12T01:00:00Z',
      'outreach',jsonb_build_object('listing_id',id_10,'company_updated_at','2026-12-12T00:00:00Z','target_role','hiring_manager','match_status','department_lead','review_email','dup1@power.test','primary_name','Old')),
    jsonb_build_object('source_table','jobs','job_id',10,'domain','power.test','updated_at','2026-12-12T02:00:00Z',
      'outreach',jsonb_build_object('listing_id',id_10,'company_updated_at','2026-12-12T00:00:00Z','target_role','founder','match_status','department_lead','review_email','wrongrole@power.test','primary_name','Wrong Role')),
    jsonb_build_object('source_table','jobs','job_id',20,'domain','huge.test','updated_at','2026-12-12T01:00:00Z',
      'outreach',jsonb_build_object('listing_id',id_20,'company_updated_at','2026-12-12T00:00:00Z','target_role','hiring_manager','match_status','department_lead','review_email','huge@huge.test','primary_name','Too Big')),
    jsonb_build_object('source_table','jobs','job_id',21,'domain','cap.test','updated_at','2026-12-12T01:00:00Z',
      'outreach',jsonb_build_object('listing_id',id_21,'company_updated_at','2026-12-12T00:00:00Z','target_role','hiring_manager','match_status','matched','primary_email','ok@cap.test','primary_email_verified','verified','source_provider','apollo','confidence','high')),
    jsonb_build_object('source_table','jobs','job_id',22,'domain','zero.test','updated_at','2026-12-12T01:00:00Z',
      'outreach',jsonb_build_object('listing_id',id_22,'company_updated_at','2026-12-12T00:00:00Z','target_role','founder','match_status','department_lead','review_email','zero@zero.test','primary_name','Zero Co')),
    jsonb_build_object('source_table','jobs','job_id',24,'domain','power.test','emails',null,'linkedin_urls',null,'updated_at','2026-12-12T01:00:00Z',
      'outreach',jsonb_build_object('listing_id',id_24,'company_updated_at','2026-12-12T00:00:00Z','target_role','hiring_manager','match_status','matched','primary_email','first@power.test','primary_email_verified','verified'))
  );
  assert public.save_job_contacts(mixed_batch) = 5;
  assert (select outreach->>'review_email'='wrongrole@power.test' from public.job_contacts where source_table='jobs' and job_id=10);
  assert (select emails='[]'::jsonb and linkedin_urls='[]'::jsonb from public.job_contacts where source_table='jobs' and job_id=24);

  -- Stale updated_at replay must not overwrite newer saved row.
  assert public.save_job_contacts(jsonb_build_array(
    jsonb_build_object('source_table','jobs','job_id',24,'domain','power.test','updated_at','2026-12-12T00:30:00Z',
      'outreach',jsonb_build_object('listing_id',id_24,'company_updated_at','2026-12-12T00:00:00Z','target_role','hiring_manager','match_status','matched','primary_email','stale@power.test','primary_email_verified','verified'))
  )) = 0;
  assert (select best_email='first@power.test' from public.v_job_outreach_contacts where job_id=24);

  -- Role mismatch and employee_count bounds (>5_000_000 and 0 vs 5_000_000).
  assert (select review_email is null and review_name is null and review_title is null
          from public.v_job_outreach_contacts where job_id=10);
  assert (select target_role='unknown' and size_bucket='unknown' and best_email is null and review_email is null
          from public.v_job_outreach_contacts where job_id=20);
  assert (select target_role='hiring_manager' and size_bucket='enterprise_gt300' and best_email='ok@cap.test'
          from public.v_job_outreach_contacts where job_id=21);
  assert (select target_role='unknown' and size_bucket='unknown' and best_email is null and review_email is null
          from public.v_job_outreach_contacts where job_id=22);

  -- Direct malformed JSONB rows in job_contacts must not break v_job_outreach_contacts.
  insert into public.job_contacts(source_table,job_id,domain,outreach) values
    ('jobs',23,'power.test',jsonb_build_object('listing_id','oops','company_updated_at','2026-02-30T00:00:00Z','restricted','maybe')),
    ('jobs',25,'power.test',jsonb_build_object('listing_id',id_25 + 999,'restricted',true));
  insert into public.job_contacts(source_table,job_id,domain,outreach) values
    ('jobs',12,'','[]'::jsonb),
    ('jobs',13,'','"oops"'::jsonb);
  assert (select match_status='pending' and not outreach_restricted from public.v_job_outreach_contacts where job_id=23);
  assert (select not outreach_restricted from public.v_job_outreach_contacts where job_id=25);
  assert (select match_status='pending' and not outreach_restricted from public.v_job_outreach_contacts where job_id=12);
  assert (select match_status='pending' and not outreach_restricted from public.v_job_outreach_contacts where job_id=13);

  -- Secondary contacts inherit the listing checks and get separate sheet rows.
  update public.job_contacts set outreach = outreach || '{
    "department":"Sales","additional_contacts":[
      {"target_role":"hiring_manager","match_status":"matched","primary_email":"second@power.test","primary_email_verified":"verified"},
      {"target_role":"founder","match_status":"matched","primary_email":"wrong@power.test","primary_email_verified":"verified"}
    ]}'::jsonb where job_id=24;
  assert (select count(*)=3 and count(best_email)=2 from public.v_job_outreach_contacts where job_id=24);
  assert (select best_email='second@power.test' and mapped_department='Sales'
          from public.v_job_outreach_contacts where job_id=24 and contact_index=2);

  -- A band can prove the role without a fabricated employee_count.
  update public.company_contacts set employee_count=null, headcount_source='reported_range',
    discovery='{"employee_min":18000,"employee_max":19000}' where domain='power.test';
  assert (select count(best_email)=2 from public.v_job_outreach_contacts where job_id=24);
  update public.company_contacts set discovery='{"employee_min":11,"employee_max":50}' where domain='power.test';
  assert (select count(best_email)=0 from public.v_job_outreach_contacts where job_id=24);
  update public.company_contacts set discovery='{"employee_min":"bad","employee_max":50}' where domain='power.test';
  assert (select count(best_email)=0 from public.v_job_outreach_contacts where job_id=24);
  update public.company_contacts set employee_count=40, headcount_source=null, discovery='{}' where domain='power.test';

  -- Edits and manual locks invalidate old matches while keeping outreach_restricted keyed to listing_id.
  update public.company_contacts set manual_override=true, updated_at=now();
  assert (select count(best_email) from public.v_job_outreach_contacts) = 0;
  assert (select outreach_restricted and review_email is null
          from public.v_job_outreach_contacts where source_table='jobs' and job_id=1);
end $$;
rollback;
