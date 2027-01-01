-- Publication reviews run with an empty search path, including nested triggers.
CREATE OR REPLACE FUNCTION public.set_sustain_sector_from_company()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
BEGIN
  SELECT c.sustain_sector
  INTO NEW.sustain_sector
  FROM public.companies c
  WHERE LOWER(c.name) = LOWER(NEW.company_name)
  LIMIT 1;

  RETURN NEW;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sync_sustain_sector_combined()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE
  sector_value TEXT;
BEGIN
  SELECT c.sustain_sector
  INTO sector_value
  FROM public.companies c
  WHERE LOWER(c.name) = LOWER(NEW.company_name)
  LIMIT 1;

  IF sector_value IS NULL THEN
    SELECT cs.sustain_sector
    INTO sector_value
    FROM public.companies_sustain cs
    WHERE LOWER(cs.company_name) = LOWER(NEW.company_name)
    LIMIT 1;
  END IF;

  NEW.sustain_sector := sector_value;

  RETURN NEW;
END;
$function$;
