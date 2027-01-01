insert into public.companies_sustain (company_name,company_url,careers_url,ats_detected,jobs_page_url)
select employer, homepage, board, 'Workday', board
from (values
 ('Morningstar','https://www.morningstar.com','https://morningstar.wd5.myworkdayjobs.com/en-US/morningstar'),
 ('S&P Global','https://www.spglobal.com','https://spgi.wd5.myworkdayjobs.com/en-US/SPGI_Careers'),
 ('Nasdaq','https://www.nasdaq.com','https://nasdaq.wd1.myworkdayjobs.com/en-US/Global_External_Site')
) f(employer,homepage,board)
where not exists (select from public.companies_sustain c where lower(c.company_name)=lower(employer) or c.jobs_page_url=board)
returning id,company_name;
