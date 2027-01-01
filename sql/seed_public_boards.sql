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

-- Public tenant IDs from the employers' careers pages.
UPDATE public.companies_sustain c SET jobs_page_url=f.new_url
FROM (VALUES
 (200,'https://boards.greenhouse.io/zafin','https://job-boards.greenhouse.io/zafinlabsamericasinc'),
 (253,'https://boards.greenhouse.io/aidash','https://job-boards.greenhouse.io/aidashinc'),
 (203,'https://jobs.ashbyhq.com/pulsora','https://jobs.ashbyhq.com/Pulsora%20Inc')
) AS f(id,old_url,new_url)
WHERE c.id=f.id AND c.jobs_page_url=f.old_url
RETURNING company_name;

-- Read the public employer portals instead of the legacy candidate login links.
UPDATE public.companies_sustain c SET jobs_page_url=f.new_url
FROM (VALUES
 ('EY','https://career5.successfactors.eu/careers?company=EYHRISPRD1','https://careers.ey.com/ey/search/'),
 ('Nordex SE','https://career5.successfactors.com/career?company=nordexse','https://jobs.nordex-online.com/search/'),
 ('Bureau Veritas','https://career5.successfactors.com/career?company=BVPROD','https://careers.bureauveritas.com/search/')
) AS f(employer,old_url,new_url)
WHERE c.company_name=f.employer AND c.jobs_page_url=f.old_url
RETURNING company_name;
