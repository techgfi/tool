-- Preserve the board identity even if there is no matching main ATS URL.
alter table public.scrapes add column if not exists company_sustain_id bigint
  references public.companies_sustain(id) on delete set null;

-- A hold affects only the later daily poll. Never modify a manual schedule.
create or replace view public.board_poll_holds with (security_invoker=true) as
with observations as (
 select case when company_sustain_id is null then 'jobs' else 'jobs_sustain' end src,
        coalesce(company_sustain_id::text,ats_website_id::text) board, created_at, status
 from public.scrapes
 where created_at between now()-interval '30 days' and now()
 and status in ('success','empty','failed')
), history as (
 select src,board,max(created_at) last_poll,
        count(distinct (created_at at time zone 'UTC')::date) days_seen,
        (array_agg(status::text order by created_at desc, status='failed'))[1:3] recent
 from observations where board is not null group by src,board
), productive as (
 select 'jobs' src,s.ats_website_id::text board from public.jobs j
 join public.scrapes s on s.id=j.scrape_id where j.created_at>=now()-interval '30 days'
 union
 select 'jobs_sustain',company_sustain_id::text from public.jobs_sustain
 where created_at>=now()-interval '30 days'
)
select src,board,last_poll+interval '12 hours' as resume_at,
 case when recent=array['failed','failed','failed'] then 'failures' else 'quiet' end reason
from history h
where last_poll>now()-interval '12 hours'
 and (last_poll at time zone 'UTC')::date=(now() at time zone 'UTC')::date
 and (days_seen>=10 or (days_seen>=2 and recent=array['failed','failed','failed']))
 and not exists (select from productive p where p.src=h.src and p.board=h.board);
revoke all on public.board_poll_holds from public,anon,authenticated;
grant select on public.board_poll_holds to service_role;
-- The scheduler reads with the existing anon scraper identity. Underlying RLS still applies.
grant select on public.board_poll_holds to anon;
