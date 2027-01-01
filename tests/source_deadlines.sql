\set ON_ERROR_STOP on
begin;
create table public.jobs(id bigint);
create table public.jobs_sustain(id bigint);
create table public.jobs_uploadable_wp(
  id bigint primary key, published_at date, expiry_date date, is_synced boolean
);
insert into public.jobs_uploadable_wp values (1,current_date,null,false);
\ir ../sql/source_deadlines.sql
\ir ../sql/source_deadlines.sql
insert into public.jobs_uploadable_wp (id,published_at,application_deadline)
values (2,current_date,current_date+5),(3,current_date,current_date+200);
-- An older importer patches every listing to a fixed 90-day lifetime.
update public.jobs_uploadable_wp set is_synced=true, expiry_date=current_date+90;
do $$
begin
  if (select expiry_date from public.jobs_uploadable_wp where id=1) is distinct from current_date+90 then
    raise exception 'Default expiry was changed';
  end if;
  if (select expiry_date from public.jobs_uploadable_wp where id=2) is distinct from current_date+5 then
    raise exception 'Employer deadline was extended by a sync';
  end if;
  if (select expiry_date from public.jobs_uploadable_wp where id=3) is distinct from current_date+90 then
    raise exception 'Long application window bypassed retention';
  end if;
  update public.jobs_uploadable_wp set expiry_date=current_date-1 where id=2;
  if (select expiry_date from public.jobs_uploadable_wp where id=2) is distinct from current_date-1 then
    raise exception 'Earlier closure was ignored';
  end if;
end $$;
rollback;
