import os
import re
import random
import string
import pandas as pd
import torch
from dotenv import load_dotenv
from supabase import create_client, Client
from urllib.parse import urlparse, urlunparse
from rapidfuzz import process, fuzz
from sentence_transformers import SentenceTransformer, util
from pathlib import Path
import sys

# Support the direct script entry points used by Actions.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from publishing import Enrichment, publish

load_dotenv()

# ==================================================
# CONFIGURATION
# ==================================================

SOURCE_TABLE = "jobs_sustain"

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

enrichment = Enrichment()

UTM_QUERY_PARAM = "ref=growthforimpact.co&utm_source=growthforimpact.co&utm_medium=referral"

# ==================================================
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

print("Loading Department Embedding Models...")
try:
    embedder = SentenceTransformer("all-MiniLM-L6-v2")
    print("✅ Models loaded successfully")
except Exception as e:
    print(f"❌ Failed to load models: {e}")
    exit(1)

# ==================================================
# CATEGORIES & MAPPING
# ==================================================

KEYWORD_RULES = [
    (r"\b(ehs|hse|she|environmental\s+health|occupational\s+health|safety\s+(?:officer|engineer|manager)|health\s+and\s+safety)\b", "EHS / HSE (Environmental Health & Safety)"),
    (r"\b(reporting|gri|sasb|tcfd|csrd|esg\s+reporting|sustainability\s+reporting|audit|lca|life\s+cycle\s+assessment|esg\s+compliance)\b", "Environmental, ESG & Sustainability"),
    (r"\b(climate\s+data|esg\s+data|esg\s+(?:analyst|analytics)|sustainability\s+(?:analyst|data)|climate\s+analytics|gis|geospatial)\b", "Climate Data & ESG Analytics"),
    (r"\b(solar|pv|photovoltaic|rooftop|distributed\s+energy|microgrid)\b", "Solar & Distributed Energy"),
    (r"\b(renewable|clean\s*tech|wind|geothermal|biomass|bess|battery\s+storage|ev\s+|electric\s+vehicle)\b", "Renewable Energy & Clean Tech"),
    (r"\b(climate\s+finance|impact\s+investing|green\s+bonds|esg\s+investing|sustainable\s+finance|investment\s+analyst)\b", "Climate Finance & Impact Investing"),
    (r"\b(supply\s+chain|procurement|logistics|scope\s+3|sustainable\s+sourcing)\b", "Sustainable Supply Chain"),
    (r"\b(green\s+building|leed|breeam|sustainable\s+infrastructure|civil\s+engineer|mep|energy\s+efficiency|hvac)\b", "Green Engineering & Sustainable Infrastructure"),
    (r"\b(water|wastewater|hydrology|hydrogeology|desalination|effluent)\b", "Water & Wastewater Management"),
    (r"\b(ecology|ecological|biodiversity|conservation|wildlife|forestry|marine\s+biology|zoology)\b", "Ecology & Biodiversity"),
    (r"\b(carbon|ghg|greenhouse\s+gas|net\s*zero|decarbonization|emissions|climate\s+action)\b", "Climate & Carbon Management"),
    (r"\b(education|skilling|training|capacity\s+building|climate\s+literacy|curriculum)\b", "Climate Education & Skilling"),
    (r"\b(waste\s+management|circular\s+economy|pollution|remediation|environmental\s+(?:scientist|consultant|manager|planner))\b", "Environmental Management"),
    (r"\b(sustainability|esg|environmental\s+social|corporate\s+responsibility|csr)\b", "Environmental, ESG & Sustainability"),
]

CATEGORIES = [
    "Environmental, ESG & Sustainability",
    "Climate & Carbon Management",
    "Renewable Energy & Clean Tech",
    "Environmental Management",
    "EHS / HSE (Environmental Health & Safety)",
    "Ecology & Biodiversity",
    "Water & Wastewater Management",
    "Climate Data & ESG Analytics",
    "Green Engineering & Sustainable Infrastructure",
    "Solar & Distributed Energy",
    "Climate Finance & Impact Investing",
    "Sustainable Supply Chain",
    "Climate Education & Skilling"
]

print("Encoding categories...")
CATEGORY_EMBEDDINGS = embedder.encode(CATEGORIES, convert_to_tensor=True)

def map_department(text):
    if pd.isna(text) or not str(text).strip():
        return "Environmental, ESG & Sustainability"

    text_clean = str(text).strip().lower()

    for pattern, category in KEYWORD_RULES:
        if re.search(pattern, text_clean, re.IGNORECASE):
            return category

    emb = embedder.encode(text_clean, convert_to_tensor=True)
    scores = util.cos_sim(emb, CATEGORY_EMBEDDINGS)[0]
    idx = torch.argmax(scores).item()

    if scores[idx].item() >= 0.30:
        return CATEGORIES[idx]

    return "Environmental, ESG & Sustainability"


# ==================================================
# LOCATION STANDARDIZATION
# ==================================================

LOCATION_CACHE = {}
INDIA_LOCATION_CACHE = {}

# ---- Static India City -> (City, State) lookup, fast path, no API calls ----
CITY_STATE_MAP = {
    # Karnataka
    "bangalore": ("Bangalore", "Karnataka"), "bengaluru": ("Bangalore", "Karnataka"),
    "mysore": ("Mysore", "Karnataka"), "mysuru": ("Mysore", "Karnataka"),
    "hubli": ("Hubli", "Karnataka"), "mangalore": ("Mangalore", "Karnataka"),
    "belgaum": ("Belgaum", "Karnataka"), "gadag": ("Gadag", "Karnataka"),
    "koppal": ("Koppal", "Karnataka"), "honnavar": ("Honnavar", "Karnataka"),
    "vijayapura": ("Vijayapura", "Karnataka"), "dharwad": ("Dharwad", "Karnataka"),
    "honwad": ("Honwad", "Karnataka"),

    # Maharashtra
    "mumbai": ("Mumbai", "Maharashtra"), "navi mumbai": ("Navi Mumbai", "Maharashtra"),
    "pune": ("Pune", "Maharashtra"), "nagpur": ("Nagpur", "Maharashtra"),
    "nashik": ("Nashik", "Maharashtra"), "thane": ("Thane", "Maharashtra"),
    "aurangabad": ("Aurangabad", "Maharashtra"), "solapur": ("Solapur", "Maharashtra"),
    "kolhapur": ("Kolhapur", "Maharashtra"),

    # Delhi/NCR
    "delhi": ("Delhi", "Delhi"), "new delhi": ("New Delhi", "Delhi"),
    "delhi ncr": ("Delhi", "Delhi"), "ncr": ("Delhi", "Delhi"),
    "noida": ("Noida", "Uttar Pradesh"), "greater noida": ("Greater Noida", "Uttar Pradesh"),
    "gurugram": ("Gurugram", "Haryana"), "gurgaon": ("Gurugram", "Haryana"),
    "faridabad": ("Faridabad", "Haryana"), "ghaziabad": ("Ghaziabad", "Uttar Pradesh"),

    # Tamil Nadu
    "chennai": ("Chennai", "Tamil Nadu"), "coimbatore": ("Coimbatore", "Tamil Nadu"),
    "madurai": ("Madurai", "Tamil Nadu"), "dindigul": ("Dindigul", "Tamil Nadu"),

    # Telangana / AP
    "hyderabad": ("Hyderabad", "Telangana"), "secunderabad": ("Secunderabad", "Telangana"),
    "maheshwaram": ("Maheshwaram", "Telangana"),
    "visakhapatnam": ("Visakhapatnam", "Andhra Pradesh"), "vizag": ("Visakhapatnam", "Andhra Pradesh"),

    # West Bengal
    "kolkata": ("Kolkata", "West Bengal"), "barrackpore": ("Barrackpore", "West Bengal"),
    "bardhaman": ("Bardhaman", "West Bengal"), "burdwan": ("Bardhaman", "West Bengal"),
    "siliguri": ("Siliguri", "West Bengal"), "chinsurah": ("Chinsurah", "West Bengal"),
    "naihati": ("Naihati", "West Bengal"), "madhyamgram": ("Madhyamgram", "West Bengal"),
    "saltlake": ("Kolkata", "West Bengal"), "salt lake": ("Kolkata", "West Bengal"),
    "dinhata": ("Dinhata", "West Bengal"),

    # Rajasthan
    "jaipur": ("Jaipur", "Rajasthan"), "bagru": ("Bagru", "Rajasthan"),
    "jodhpur": ("Jodhpur", "Rajasthan"), "udaipur": ("Udaipur", "Rajasthan"),
    "kota": ("Kota", "Rajasthan"),

    # Gujarat
    "ahmedabad": ("Ahmedabad", "Gujarat"), "gandhinagar": ("Gandhinagar", "Gujarat"),
    "surat": ("Surat", "Gujarat"), "vadodara": ("Vadodara", "Gujarat"),

    # Kerala
    "cochin": ("Kochi", "Kerala"), "kochi": ("Kochi", "Kerala"),
    "thiruvananthapuram": ("Thiruvananthapuram", "Kerala"), "trivandrum": ("Thiruvananthapuram", "Kerala"),
    "kozhikode": ("Kozhikode", "Kerala"), "calicut": ("Kozhikode", "Kerala"),

    # Madhya Pradesh
    "bhopal": ("Bhopal", "Madhya Pradesh"), "indore": ("Indore", "Madhya Pradesh"),
    "gwalior": ("Gwalior", "Madhya Pradesh"),

    # Uttarakhand
    "roorkee": ("Roorkee", "Uttarakhand"), "dehradun": ("Dehradun", "Uttarakhand"),
    "haridwar": ("Haridwar", "Uttarakhand"),

    # Bihar
    "patna": ("Patna", "Bihar"), "madhubani": ("Madhubani", "Bihar"),

    # Goa
    "goa": ("Goa", "Goa"), "mormugao": ("Mormugao", "Goa"), "panaji": ("Panaji", "Goa"),

    # Punjab / Haryana
    "chandigarh": ("Chandigarh", "Chandigarh"), "ludhiana": ("Ludhiana", "Punjab"),
    "amritsar": ("Amritsar", "Punjab"),

    # UP other
    "lucknow": ("Lucknow", "Uttar Pradesh"), "kanpur": ("Kanpur", "Uttar Pradesh"),
    "agra": ("Agra", "Uttar Pradesh"),
}

INDIAN_STATES = {
    "karnataka", "maharashtra", "tamil nadu", "telangana", "andhra pradesh",
    "west bengal", "rajasthan", "gujarat", "kerala", "madhya pradesh",
    "uttarakhand", "bihar", "goa", "punjab", "haryana", "uttar pradesh", "delhi",
    "chandigarh", "assam", "odisha", "jharkhand", "chhattisgarh",
}

CITY_KEYS = list(CITY_STATE_MAP.keys())

# Tokens that prove the job is NOT in India. Checked only after the India
# signals, so "Bangalore, India" is never misread because of a stray token.
NON_INDIA_MARKERS = {
    # Countries / regions
    # "us" is safe here because the India signals (india token, city, state)
    # are all checked before markers, and \bus\b cannot match inside a word.
    "us", "usa", "u.s.", "u.s.a.", "united states", "america", "canada", "uk",
    "united kingdom", "england", "scotland", "wales", "ireland", "germany",
    "france", "spain", "italy", "netherlands", "belgium", "sweden", "norway",
    "denmark", "finland", "poland", "switzerland", "austria", "portugal",
    "greece", "czechia", "hungary", "romania", "russia", "ukraine", "turkey",
    "australia", "new zealand", "singapore", "malaysia", "indonesia",
    "philippines", "thailand", "vietnam", "japan", "china", "hong kong",
    "taiwan", "south korea", "uae", "united arab emirates", "dubai",
    "abu dhabi", "saudi arabia", "qatar", "kuwait", "oman", "bahrain",
    "israel", "egypt", "kenya", "nigeria", "south africa", "ghana",
    "tanzania", "uganda", "ethiopia", "rwanda", "brazil", "mexico",
    "argentina", "chile", "colombia", "peru", "bangladesh", "pakistan",
    "sri lanka", "nepal", "bhutan", "myanmar", "maldives", "afghanistan",
    "mauritius", "europe", "emea", "apac", "latam",
    # US states / cities that trip up naive India matching
    "indiana", "indianapolis", "california", "texas", "new york", "washington",
    "massachusetts", "illinois", "colorado", "georgia", "florida", "virginia",
    "san francisco", "los angeles", "boston", "chicago", "seattle", "austin",
    "denver", "atlanta", "houston", "dallas", "philadelphia",
    # Other common non-India metros
    "london", "manchester", "paris", "berlin", "munich", "amsterdam",
    "brussels", "zurich", "geneva", "dublin", "toronto", "vancouver",
    "montreal", "sydney", "melbourne", "auckland", "nairobi", "lagos",
    "cape town", "johannesburg", "bangkok", "jakarta", "manila", "tokyo",
    "shanghai", "beijing", "seoul",
}

LOCATION_NOISE_PATTERNS = [
    r"\bhub\b", r"\bregistered office\b", r"\bcorporate\b", r"\br&d centre\b",
    r"\bhead office\b", r"\bbranch\b", r"\bunit\s*\d*\b", r"\bmall\b",
]

REMOTE_PATTERN = re.compile(r"\b(remote|work\s*from\s*home|wfh|anywhere)\b", re.IGNORECASE)

def clean_location(text: str) -> str:
    """Clean raw location text before standardization. Case is preserved so the
    title-case fallback still reads correctly."""
    if not text or pd.isna(text) or str(text).lower() == 'nan':
        return ""
    t = str(text).strip()
    t = re.sub(r"\.\.\+\s*\d+", "", t)
    t = re.sub(r"\(.*?\)", "", t)
    t = re.sub(r"\d+\/\d+|\d+\s*mw.*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"sector[-\s]*\d+[a-z]*", "", t, flags=re.IGNORECASE)
    for pat in LOCATION_NOISE_PATTERNS:
        t = re.sub(pat, "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*-\s*$", "", t)
    t = re.sub(r",\s*,+", ",", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip(" ,-")

def lookup_city(fragment: str, score_cutoff=90):
    """Exact match first, then strict fuzzy match with a length-ratio guard
    to avoid false positives on short strings (e.g. 'Bhagra' vs 'Agra')."""
    frag = fragment.strip().lower()
    if not frag:
        return None
    if frag in CITY_STATE_MAP:
        return CITY_STATE_MAP[frag]

    match = process.extractOne(frag, CITY_KEYS, scorer=fuzz.ratio, score_cutoff=score_cutoff)
    if match:
        matched_key = match[0]
        len_ratio = min(len(frag), len(matched_key)) / max(len(frag), len(matched_key))
        if len_ratio < 0.7:
            return None
        return CITY_STATE_MAP[matched_key]
    return None

def standardize_location_offline(cleaned: str):
    """Returns (result_string, resolved: bool). Static lookup only - no network."""
    if not cleaned:
        return "", True

    fragments = [f.strip() for f in cleaned.split(",") if f.strip()]

    found_cities = []
    found_states = []
    saw_india = False
    for frag in fragments:
        low = frag.lower()
        if low == "india":
            saw_india = True
            continue
        if low in INDIAN_STATES and low not in CITY_STATE_MAP:
            if frag.title() not in found_states:
                found_states.append(frag.title())
            continue
        result = lookup_city(frag)
        if result:
            city, state = result
            if city not in [c for c, s in found_cities]:
                found_cities.append((city, state))

    if not found_cities:
        # State-only ("Karnataka") or country-only ("India") strings still
        # resolve offline - no reason to spend an LLM call on them.
        if found_states:
            return f"{', '.join(found_states[:2])}, India", True
        if saw_india and len(fragments) == 1:
            return "India", True
        return "", False  # unresolved -> caller should try LLM fallback

    if len(found_cities) == 1:
        city, state = found_cities[0]
        return f"{city}, {state}, India", True

    states = set(s for c, s in found_cities)
    city_names = [c for c, s in found_cities[:2]]
    if len(states) == 1:
        state = found_cities[0][1]
        city_names = [c for c in city_names if c.lower() != state.lower()]
        if not city_names:
            city_names = [found_cities[0][0]]
        return f"{', '.join(city_names)}, {state}, India", True
    return f"{', '.join(city_names)}, India", True

LOCATION_PROMPT_TEMPLATE = """You are a location normalization engine.

Normalize the input into ONE of these formats, and output ONLY the result on a single line — no explanation:

1. Single city: City, State, Country
2. Multiple cities, same country: City1, City2, Country
3. If not a real, identifiable place: UNKNOWN

Input: {location}
Output:"""

def post_process_location(llm_output: str) -> str:
    """Enforce the format: City1, City2, Country (No State)"""
    if not llm_output:
        return ""
    text = llm_output.strip().strip(",").strip()
    if text.upper() == "UNKNOWN":
        return ""

    parts = [p.strip() for p in text.split(",") if p.strip()]
    if not parts:
        return ""

    deduped = []
    for p in parts:
        if not deduped or deduped[-1].lower() != p.lower():
            deduped.append(p)
    parts = deduped

    if len(parts) <= 3:
        return ", ".join(parts)

    country = parts[-1]
    cities = list(dict.fromkeys(parts[:-1]))
    if country in cities:
        cities.remove(country)
    return f"{', '.join(cities[:2])}, {country}"

def call_groq_location(cleaned_loc: str):
    return enrichment.complete(LOCATION_PROMPT_TEMPLATE.format(location=cleaned_loc))


def standardize_single_location(raw_location: str) -> str:
    """Standardize a single location: offline lookup first, LLM only as fallback."""
    if not raw_location:
        return ""

    raw_lower = str(raw_location).lower()

    cleaned_loc = clean_location(raw_location)
    if not cleaned_loc:
        # Everything was noise - still surface Remote/Head Office if that is what it was
        if REMOTE_PATTERN.search(raw_lower):
            return "Remote"
        if "head office" in raw_lower:
            return "Head Office"
        return ""

    lower = cleaned_loc.lower()
    if lower in LOCATION_CACHE:
        return LOCATION_CACHE[lower]

    # 1. Try fast offline lookup (no API call)
    result, resolved = standardize_location_offline(cleaned_loc)
    if resolved and result:
        LOCATION_CACHE[lower] = result
        return result

    # Remote-only strings resolve to Remote once no city was found
    if REMOTE_PATTERN.search(lower):
        LOCATION_CACHE[lower] = "Remote"
        return "Remote"
    if "head office" in raw_lower:
        return "Head Office"
    if resolved:
        LOCATION_CACHE[lower] = result
        return result

    # 2. Fall back to LLM only for what the lookup couldn't resolve
    raw_result = call_groq_location(cleaned_loc)
    if raw_result is None:
        print(f"  [FAILED] '{cleaned_loc}' - LLM call failed after retries, falling back to title case")
        result = cleaned_loc.title()
    else:
        first_line = raw_result.split("\n")[0]
        result = post_process_location(first_line)
        if not result:
            print(f"  [UNRESOLVED] '{cleaned_loc}' -> raw LLM output: {raw_result!r}, falling back to title case")
            result = cleaned_loc.title()

    LOCATION_CACHE[lower] = result
    return result

def standardize_location(raw_location: str) -> str:
    """Main function to standardize location - to be used in the pipeline"""
    if pd.isna(raw_location) or not str(raw_location).strip():
        return ""

    return standardize_single_location(str(raw_location))

INDIA_TOKEN_PATTERN = re.compile(r"\bindia\b", re.IGNORECASE)

def _offline_india_check(location_lower: str):
    """Deterministic India check. Returns True / False / None (undecided).
    Runs before any LLM call so India jobs are never lost to an API failure."""
    if not location_lower:
        return None

    # 1. Explicit "India" wins. \b keeps 'Indiana'/'Indianapolis' out.
    if INDIA_TOKEN_PATTERN.search(location_lower):
        return True

    fragments = [f.strip() for f in re.split(r"[,;/|]|\s+-\s+", location_lower) if f.strip()]

    # 2. Exact Indian city or state match -> India.
    for frag in fragments:
        if frag in CITY_STATE_MAP or frag in INDIAN_STATES:
            return True

    # 3. Explicit non-India marker -> not India.
    for marker in NON_INDIA_MARKERS:
        if re.search(rf"\b{re.escape(marker)}\b", location_lower):
            return False

    # 4. Fuzzy Indian city match, stricter cutoff than display standardization
    #    because a false positive here admits a foreign job.
    for frag in fragments:
        if lookup_city(frag, score_cutoff=95):
            return True

    # 5. Bare "Remote" with no country attached. The India-check prompt has
    #    always said "Remote = True", but the LLM answered False often enough
    #    to drop these. Decide it here instead. Reached only after step 3, so
    #    "Remote, USA" has already been rejected.
    if REMOTE_PATTERN.search(location_lower):
        without_remote = REMOTE_PATTERN.sub("", location_lower)
        if not re.sub(r"[\s,;/|()\-]+", "", without_remote):
            return True

    return None

def is_india_location(location_str: str, standardized: str = None) -> bool:
    """
    STRICT India physical location check using RAW jobs_sustain.location.
    Offline rules decide first; the LLM is only consulted when they can't.
    """

    if not location_str or pd.isna(location_str):
        return False

    location_lower = str(location_str).strip().lower()

    # Cache
    if location_lower in INDIA_LOCATION_CACHE:
        return INDIA_LOCATION_CACHE[location_lower]

    # Offline decision on the raw text
    offline = _offline_india_check(location_lower)

    # Offline decision on the standardized text (e.g. "Bangalore" -> "..., India")
    if offline is None and standardized:
        offline = _offline_india_check(str(standardized).strip().lower())

    if offline is not None:
        INDIA_LOCATION_CACHE[location_lower] = offline
        return offline

    prompt = f"""
You are a geography validator.

Question:
Is this job location physically inside the country India?

Location: "{location_str}"

Rules:
- Return ONLY True or False.
- Indianapolis, Indiana = False
- Indiana (USA) = False
- Any USA location = False
- Remote outside India = False
- Remote India = True
- Remote = True
- If unclear = False
- No explanations.

Answer:
"""

    answer = enrichment.complete(prompt, system="Return ONLY True or False.")
    matches = re.findall(r"\b(true|false)\b", (answer or "").lower())
    if matches:
        is_india = matches[-1] == "true"
        INDIA_LOCATION_CACHE[location_lower] = is_india
        return is_india

    # The LLM never gave a usable answer. Do not treat that as "not India" -
    # keep the job only when the text has no non-India marker at all, so an
    # API outage cannot silently wipe out a batch of Indian jobs.
    fallback = not any(
        re.search(rf"\b{re.escape(marker)}\b", location_lower)
        for marker in NON_INDIA_MARKERS
    )
    print(f"India check inconclusive for '{location_str}' -> defaulting to {fallback}")
    INDIA_LOCATION_CACHE[location_lower] = fallback
    return fallback
# ==================================================
# UTILS & HELPERS
# ==================================================

def generate_slug(job_title, company_name):
    def slugify(text):
        if pd.isna(text):
            return ""
        text = str(text).lower()
        text = re.sub(r"[^a-z0-9]+", "-", text)
        return text.strip("-")

    if pd.isna(job_title):
        return None

    comp = company_name if pd.notna(company_name) else "unknown"
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"{slugify(job_title)}-at-{slugify(comp)}-{suffix}"

PIXEL_EXCEPTION_DOMAIN = "pixxel.darwinbox.in"

def clean_utm_url(url):
    if pd.isna(url) or not str(url).startswith("http"):
        return url

    try:
        parsed = urlparse(url)

        if parsed.netloc == PIXEL_EXCEPTION_DOMAIN:
            return urlunparse((
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                "", "", ""
            ))

        current_query = parsed.query

        if current_query:
            new_query = f"{current_query}&{UTM_QUERY_PARAM}"
        else:
            new_query = UTM_QUERY_PARAM

        cleaned_url = urlunparse((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            new_query,
            parsed.fragment
        ))
        return cleaned_url

    except Exception:
        return url

def calculate_experience_string(min_exp, max_exp):
    try:
        mn = int(min_exp) if pd.notna(min_exp) else 0
        mx = int(max_exp) if pd.notna(max_exp) else 0

        if mn < 1 and mx < 1:
            return None

        if mx > mn:
            return f"{mn}-{mx} years"
        else:
            return f"{mn}+ years"
    except:
        return None

def normalize_job_type(job_type):
    jt = job_type.lower() if isinstance(job_type, str) and job_type.strip() else ""

    if "intern" in jt:
        return "Internship"

    if any(w in jt for w in [
        "freelance",
        "contract",
        "part",
        "fraction",
        "training",
        "part-time",
    ]):
        return "Contractor"

    return "Full Time"

# ==================================================
# DESCRIPTION CLEANING LOGIC
# ==================================================

def clean_val(val):
    if pd.isna(val):
        return None
    return val

def _first_if_list(x):
    if isinstance(x, list):
        return x[0] if x else None
    return x

def extract_company_data(row):
    defaults = {
        "name": "Unknown",
        "homepage_url": None,
        "logo_file_name": None,
        "description": None
    }

    try:
        # Read directly from the joined companies_sustain object
        comp = row.get("companies_sustain")

        # Supabase joins can sometimes return lists depending on relationships
        if isinstance(comp, list):
            comp = comp[0] if comp else None

        if not comp:
            return defaults

        return {
            "name": comp.get("company_name", "Unknown"),
            "homepage_url": comp.get("company_url"),
            "logo_file_name": comp.get("logo_file_name"),
            "description": comp.get("description"),
        }
    except Exception:
        return defaults


# ==================================================
# MAIN PIPELINE
# ==================================================

def build_row(row):
    raw_location = row.get("location")
    standardized_location = standardize_location(raw_location)
    if not is_india_location(raw_location, standardized_location):
        return None

    generated_description = enrichment.description(row["original_description"])
    source_dept_text = row.get("department") or row.get("title")
    mapped_department = map_department(source_dept_text)

    comp_data = extract_company_data(row)
    company_name = comp_data["name"]

    job_url_cleaned = clean_utm_url(row.get("job_url"))
    company_website_cleaned = clean_utm_url(comp_data["homepage_url"])

    internal_slug = generate_slug(row.get("title"), company_name)

    min_e = row.get("min_exp")
    max_e = row.get("max_exp")
    exp_range = calculate_experience_string(min_e, max_e)

    return {
        "job_id": int(clean_val(row["id"])),
        "source_table": SOURCE_TABLE,  # Tag source to avoid conflicts with jobs pipeline
        "company_name": company_name,
        "company_website": company_website_cleaned,
        "job_url": job_url_cleaned,
        "title": clean_val(row.get("title")),
        "published_at": row["published_date"],
        "min_ex": int(min_e) if pd.notna(min_e) else None,
        "max_ex": int(max_e) if pd.notna(max_e) else None,
        "location": standardized_location,
        "job_type": normalize_job_type(row.get("job_type")),
        "logo_file": clean_val(comp_data["logo_file_name"]),
        "internal_slug": internal_slug,
        "generated_description": generated_description,
        "company_description": clean_val(comp_data["description"]),
        "department": mapped_department,
        "industry": clean_val(row.get("industry")),
        "experience_range": exp_range,
        "is_synced": False,
    }


def run_pipeline():
    return publish(supabase, SOURCE_TABLE, "*, companies_sustain(company_name, company_url, logo_file_name, description)",
                   enrichment, build_row)


if __name__ == "__main__":
    run_pipeline()
