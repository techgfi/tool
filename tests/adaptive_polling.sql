-- Run only in an isolated database with psql, from this directory.
\set ON_ERROR_STOP on
begin;
create table companies_sustain(id bigint primary key);
create table scrapes(id int generated always as identity primary key, ats_website_id uuid, created_at timestamptz, status text);
create table jobs(scrape_id int, created_at timestamptz);
create table jobs_sustain(company_sustain_id bigint,created_at timestamptz);
\ir ../sql/adaptive_polling.sql
insert into companies_sustain values (1),(2),(3),(4),(5);
insert into scrapes(company_sustain_id,created_at,status)
 select id,now()-i*interval '1 day','empty' from companies_sustain cross join generate_series(0,10) i where id=1;
insert into scrapes(company_sustain_id,created_at,status)
 select id,now()-interval '1 minute'-i*interval '1 day','failed' from companies_sustain cross join generate_series(0,2) i where id in (2,3,4,5);
insert into jobs_sustain values (3,now());
insert into scrapes(company_sustain_id,created_at,status) values (4,now(),'success');
update scrapes set created_at=created_at-interval '1 day' where company_sustain_id=5;
insert into scrapes(ats_website_id,created_at,status)
 select '11111111-1111-1111-1111-111111111111',now()-interval '1 minute'-i*interval '1 day','failed' from generate_series(0,2) i;
do $$begin
 assert (select count(*)=3 from board_poll_holds);
 assert exists(select from board_poll_holds where board='1' and reason='quiet');
 assert exists(select from board_poll_holds where board='2' and reason='failures');
 insert into jobs select id,now() from scrapes where ats_website_id is not null limit 1;
 assert not exists(select from board_poll_holds where src='jobs');
end$$;
rollback;
