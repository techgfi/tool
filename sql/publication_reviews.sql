-- Run once before enabling maintenance. No grants to browser clients.
create table if not exists public.publication_reviews (
    publication_id bigint not null,
    source_table text not null,
    job_id bigint not null,
    job_url text not null,
    action text not null check (action in ('suspect','closed','duplicate','irrelevant','repair')),
    checked_at timestamptz not null default now(),
    before_values jsonb not null default '{}',
    changes jsonb not null default '{}',
    delivered_at timestamptz,
    primary key (publication_id, action)
);
alter table public.publication_reviews enable row level security;
revoke all on public.publication_reviews from public, anon, authenticated;
grant select,insert,update,delete on public.publication_reviews to service_role;

-- The change and its WordPress delivery record must commit together.
create or replace function public.apply_publication_review() returns trigger
language plpgsql security invoker set search_path = '' as $$
declare
    j public.jobs_uploadable_wp%rowtype;
    patch jsonb := new.changes;
begin
    select * into strict j from public.jobs_uploadable_wp
      where id = new.publication_id and job_id = new.job_id and source_table = new.source_table
        and job_url = new.job_url and is_synced is true
        and (expiry_date is null or expiry_date >= current_date) for update;
    if new.action = 'suspect' then return new; end if;
    if new.action = 'closed' and not exists (
        select from public.publication_reviews
        where publication_id=j.id and job_url=j.job_url and action='suspect'
          and checked_at between now()-interval '72 hours' and now()-interval '12 hours'
    ) then raise exception 'Missing independent closure observation'; end if;
    if new.action = 'duplicate' and not exists (
        select from public.jobs_uploadable_wp
        where id < j.id and job_url=j.job_url and is_synced is true
          and (expiry_date is null or expiry_date >= current_date)
    ) then raise exception 'No retained original'; end if;
    if new.action = 'repair' then
        if patch = '{}'::jsonb or patch - array['min_ex','max_ex','experience_range','department','generated_description'] <> '{}'::jsonb
           or (select jsonb_object_agg(k, to_jsonb(j)->k) from jsonb_object_keys(patch) k)
              is distinct from new.before_values then
            raise exception 'Invalid or stale repair';
        end if;
        update public.jobs_uploadable_wp set
          min_ex=coalesce((patch->>'min_ex')::integer,j.min_ex),
          max_ex=coalesce((patch->>'max_ex')::integer,j.max_ex),
          experience_range=coalesce(patch->>'experience_range',j.experience_range),
          department=coalesce(patch->>'department',j.department),
          generated_description=coalesce(patch->>'generated_description',j.generated_description)
          where id=j.id;
    else
        new.before_values := jsonb_build_object('expiry_date', j.expiry_date);
        update public.jobs_uploadable_wp set expiry_date=current_date-1 where id=j.id;
    end if;
    return new;
end;
$$;
drop trigger if exists apply_publication_review on public.publication_reviews;
create trigger apply_publication_review before insert on public.publication_reviews
for each row execute function public.apply_publication_review();
