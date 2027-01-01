\set ON_ERROR_STOP on
begin;
do $$
begin
  if not exists(select from pg_roles where rolname='anon') then create role anon; end if;
  if not exists(select from pg_roles where rolname='authenticated') then create role authenticated; end if;
  if not exists(select from pg_roles where rolname='service_role') then create role service_role bypassrls; end if;
end $$;
create table public.jobs_uploadable_wp (
  id bigint primary key, job_id bigint, source_table varchar, job_url varchar,
  is_synced boolean, expiry_date date, min_ex integer, max_ex integer,
  experience_range varchar, department varchar, generated_description varchar
);
grant select,update on public.jobs_uploadable_wp to service_role;
\ir ../sql/publication_reviews.sql
\ir ../sql/publication_reviews.sql
insert into public.jobs_uploadable_wp(id,job_id,source_table,job_url,is_synced,expiry_date)
select i,i,'jobs','https://example.com',true,current_date+10 from generate_series(1,4) i;
insert into public.jobs_uploadable_wp(id,job_id,source_table,job_url,is_synced,expiry_date) values
  (5,5,'jobs','https://acme.zohorecruit.in/jobs/Careers/1234567890123/Solar-Engineer?ref=a',true,current_date+10),
  (6,6,'jobs','https://acme.zohorecruit.in/jobs/Careers/1234567890123/Senior-Solar-Engineer?utm_source=x',true,current_date+10),
  (7,7,'jobs','https://jobs.smartrecruiters.com/AFRY/744000166647619-engineer',true,current_date+10),
  (8,8,'jobs','https://jobs.smartrecruiters.com/afry/744000166647619-lead?ref=foo',true,current_date+10),
  (9,9,'jobs','https://jobs.smartrecruiters.com/Other/744000166647619-lead',true,current_date+10),
  (10,10,'jobs','https://other.zohorecruit.in/jobs/Careers/1234567890123/Solar-Engineer',true,current_date+10),
  (11,11,'jobs','http://acme.zohorecruit.in/jobs/Careers/1234567890123/Solar-Engineer',true,current_date+10);
set local role service_role;
do $$
begin
  if has_table_privilege('anon','public.publication_reviews','select') then raise exception 'public reviews'; end if;
  if has_function_privilege('anon','public.publication_requisition_key(text)','execute') then raise exception 'public req key fn'; end if;
  insert into public.publication_reviews(publication_id,source_table,job_id,job_url,action)
    values (1,'jobs',1,'https://example.com','suspect');
  begin
    insert into public.publication_reviews(publication_id,source_table,job_id,job_url,action)
      values (1,'jobs',1,'https://example.com','closed');
    raise exception 'expired too early';
  exception when raise_exception then
    if sqlerrm <> 'Missing independent closure observation' then raise; end if;
  end;
  update public.publication_reviews set checked_at=now()-interval '1 day';
  insert into public.publication_reviews(publication_id,source_table,job_id,job_url,action)
    values (1,'jobs',1,'https://example.com','closed'),(3,'jobs',3,'https://example.com','duplicate'),
           (6,'jobs',6,'https://acme.zohorecruit.in/jobs/Careers/1234567890123/Senior-Solar-Engineer?utm_source=x','duplicate'),
           (8,'jobs',8,'https://jobs.smartrecruiters.com/afry/744000166647619-lead?ref=foo','duplicate');
  if (select count(*) from public.jobs_uploadable_wp where expiry_date < current_date) <> 4
     then raise exception 'wrong expiry'; end if;
  begin
    insert into public.publication_reviews(publication_id,source_table,job_id,job_url,action)
      values (9,'jobs',9,'https://jobs.smartrecruiters.com/Other/744000166647619-lead','duplicate');
    raise exception 'cross-tenant smartrecruiters matched';
  exception when raise_exception then
    if sqlerrm <> 'No retained original' then raise; end if;
  end;
  begin
    insert into public.publication_reviews(publication_id,source_table,job_id,job_url,action)
      values (10,'jobs',10,'https://other.zohorecruit.in/jobs/Careers/1234567890123/Solar-Engineer','duplicate');
    raise exception 'cross-tenant zoho matched';
  exception when raise_exception then
    if sqlerrm <> 'No retained original' then raise; end if;
  end;
  begin
    insert into public.publication_reviews(publication_id,source_table,job_id,job_url,action)
      values (11,'jobs',11,'http://acme.zohorecruit.in/jobs/Careers/1234567890123/Solar-Engineer','duplicate');
    raise exception 'http matched https';
  exception when raise_exception then
    if sqlerrm <> 'No retained original' then raise; end if;
  end;
  insert into public.publication_reviews(publication_id,source_table,job_id,job_url,action,before_values,changes)
    values (2,'jobs',2,'https://example.com','repair','{"min_ex":null,"max_ex":null}','{"min_ex":5,"max_ex":10}');
  if not exists(select from public.jobs_uploadable_wp where id=2 and min_ex=5 and max_ex=10 and is_synced)
    then raise exception 'repair failed'; end if;
  begin
    insert into public.publication_reviews(publication_id,source_table,job_id,job_url,action,before_values,changes)
      values (4,'jobs',4,'https://example.com','repair','{"min_ex":5}','{"min_ex":6}');
    raise exception 'overwrote edit';
  exception when raise_exception then
    if sqlerrm <> 'Invalid or stale repair' then raise; end if;
  end;
end $$;
rollback;
