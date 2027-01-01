insert into public.companies_sustain (company_name,company_url,careers_url,ats_detected,jobs_page_url)
select employer, homepage, board, 'Workday', board
from (values
 ('Morningstar','https://www.morningstar.com','https://morningstar.wd5.myworkdayjobs.com/en-US/morningstar'),
 ('S&P Global','https://www.spglobal.com','https://spgi.wd5.myworkdayjobs.com/en-US/SPGI_Careers'),
 ('Nasdaq','https://www.nasdaq.com','https://nasdaq.wd1.myworkdayjobs.com/en-US/Global_External_Site')
) f(employer,homepage,board)
where not exists (select from public.companies_sustain c where lower(c.company_name)=lower(employer) or c.jobs_page_url=board)
returning id,company_name;

insert into public.companies_sustain (company_name,company_url,careers_url,ats_detected,jobs_page_url)
select employer, homepage, board, 'Workday', board
from (values
 ('Columbia Sportswear','https://www.columbia.com','https://columbiasportswearcompany.wd5.myworkdayjobs.com/en-US/Columbia_Career_Site'),
 ('IFF','https://www.iff.com','https://iff.wd5.myworkdayjobs.com/en-US/IFF_Careers'),
 ('M&G','https://www.mandg.com','https://mgpru.wd3.myworkdayjobs.com/en-US/mandgprudential')
) f(employer,homepage,board)
where not exists (select from public.companies_sustain c where lower(c.company_name)=lower(employer) or c.jobs_page_url=board)
returning id,company_name;

insert into public.companies_sustain (company_name,company_url,careers_url,ats_detected,jobs_page_url)
select employer, homepage, board, 'Greenhouse', board
from (values ('Capco','https://www.capco.com','https://job-boards.greenhouse.io/capco')) f(employer,homepage,board)
where not exists (select from public.companies_sustain c where lower(c.company_name)=lower(employer) or c.jobs_page_url=board)
returning id,company_name;
