WITH feeds(name,homepage,sector,ats,url) AS (VALUES
('ReNew','https://www.renew.com','Energy generation','SuccessFactors','https://careers.renew.com/search/'),
('Vestas','https://www.vestas.com','Energy generation','SuccessFactors','https://careers.vestas.com/search/'),
('Luminous Power Technologies','https://www.luminousindia.com','Grid & storage','SuccessFactors','https://careers.luminousindia.com/search/'),
('ENGIE','https://www.engie.com','Energy generation','SuccessFactors','https://jobs.engie.com/search/'),
('SPAN','https://www.span.io','Grid & storage','Ashby','https://jobs.ashbyhq.com/span'),
('UptimeAI','https://www.uptimeai.com','Heavy industry','Ashby','https://jobs.ashbyhq.com/uptimeai')
), added AS (
 INSERT INTO public.companies(name,homepage_url,careers_url,sustain_sector,status)
 SELECT name,homepage,url,sector,'scanned' FROM feeds f WHERE NOT EXISTS
 (SELECT FROM public.companies c WHERE lower(c.name)=lower(f.name) OR c.homepage_url=f.homepage)
 RETURNING id,name,homepage_url
), employers AS (
 SELECT * FROM added UNION ALL SELECT id,name,homepage_url FROM public.companies
), corrected AS (
 UPDATE public.ats_website SET ats_url='https://gevernova.wd5.myworkdayjobs.com/en-US/Vernova_ExternalSite'
 WHERE ats_url='https://gevernova.myworkdayjobs.com/en-US/Careers'
 AND NOT EXISTS (SELECT FROM public.ats_website WHERE ats_url='https://gevernova.wd5.myworkdayjobs.com/en-US/Vernova_ExternalSite')
)
INSERT INTO public.ats_website(company_id,ats_name,ats_url)
SELECT e.id,f.ats,f.url FROM feeds f JOIN employers e ON lower(e.name)=lower(f.name) OR e.homepage_url=f.homepage
WHERE NOT EXISTS (SELECT FROM public.ats_website a WHERE a.ats_url=f.url)
RETURNING ats_url;
