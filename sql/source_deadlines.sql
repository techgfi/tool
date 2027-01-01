-- Preserve explicit employer deadlines through publishing and legacy WP syncs.
-- No changes to listings without a known deadline or to browser grants.
alter table public.jobs add column if not exists application_deadline date;
alter table public.jobs_sustain add column if not exists application_deadline date;
alter table public.jobs_uploadable_wp add column if not exists application_deadline date;

create or replace function public.gfi_cap_job_expiry() returns trigger
language plpgsql security invoker set search_path = '' as $$
begin
    new.expiry_date := least(new.expiry_date, new.application_deadline, new.published_at + 90);
    return new;
end;
$$;
revoke all on function public.gfi_cap_job_expiry() from public;
drop trigger if exists gfi_cap_job_expiry on public.jobs_uploadable_wp;
create trigger gfi_cap_job_expiry before insert or update of expiry_date, application_deadline, published_at
  on public.jobs_uploadable_wp for each row when (new.application_deadline is not null)
  execute function public.gfi_cap_job_expiry();
