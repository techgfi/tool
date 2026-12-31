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
set local role service_role;
do $$
begin
  if has_table_privilege('anon','public.publication_reviews','select') then raise exception 'public reviews'; end if;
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
    values (1,'jobs',1,'https://example.com','closed'),(3,'jobs',3,'https://example.com','duplicate');
  if (select count(*) from public.jobs_uploadable_wp where expiry_date < current_date) <> 2
     then raise exception 'wrong expiry'; end if;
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
