"""Shared location normalization, India filtering, and listing format helpers."""

import html as _html
import random
import re
import string
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import pycountry
from rapidfuzz import fuzz, process

UTM_PARAMS = {
    "ref": "growthforimpact.co",
    "utm_source": "growthforimpact.co",
    "utm_medium": "referral",
}
PIXEL_EXCEPTION_DOMAIN = "pixxel.darwinbox.in"

CITY_STATE_MAP = {
    # Karnataka
    "bangalore": ("Bangalore", "Karnataka"), "bengaluru": ("Bangalore", "Karnataka"),
    "mysore": ("Mysore", "Karnataka"), "mysuru": ("Mysore", "Karnataka"),
    "hubli": ("Hubli", "Karnataka"), "hubballi": ("Hubli", "Karnataka"),
    "mangalore": ("Mangalore", "Karnataka"), "mangaluru": ("Mangalore", "Karnataka"),
    "belgaum": ("Belgaum", "Karnataka"), "belagavi": ("Belgaum", "Karnataka"),
    "gadag": ("Gadag", "Karnataka"), "koppal": ("Koppal", "Karnataka"),
    "honnavar": ("Honnavar", "Karnataka"), "vijayapura": ("Vijayapura", "Karnataka"),
    "dharwad": ("Dharwad", "Karnataka"), "honwad": ("Honwad", "Karnataka"),
    "kalaburagi": ("Kalaburagi", "Karnataka"), "tumakuru": ("Tumakuru", "Karnataka"),
    # Maharashtra
    "mumbai": ("Mumbai", "Maharashtra"), "navi mumbai": ("Navi Mumbai", "Maharashtra"),
    "pune": ("Pune", "Maharashtra"), "nagpur": ("Nagpur", "Maharashtra"),
    "nashik": ("Nashik", "Maharashtra"), "thane": ("Thane", "Maharashtra"),
    "aurangabad": ("Aurangabad", "Maharashtra"),
    "chhatrapati sambhajinagar": ("Chhatrapati Sambhajinagar", "Maharashtra"),
    "sambhajinagar": ("Chhatrapati Sambhajinagar", "Maharashtra"),
    "solapur": ("Solapur", "Maharashtra"), "kolhapur": ("Kolhapur", "Maharashtra"),
    "panvel": ("Panvel", "Maharashtra"), "kalyan": ("Kalyan", "Maharashtra"),
    "dombivli": ("Dombivli", "Maharashtra"), "vasai": ("Vasai", "Maharashtra"),
    "virar": ("Virar", "Maharashtra"), "bhiwandi": ("Bhiwandi", "Maharashtra"),
    "chakan": ("Chakan", "Maharashtra"), "talegaon": ("Talegaon", "Maharashtra"),
    "hinjewadi": ("Pune", "Maharashtra"), "pimpri": ("Pimpri-Chinchwad", "Maharashtra"),
    "chinchwad": ("Pimpri-Chinchwad", "Maharashtra"), "amravati": ("Amravati", "Maharashtra"),
    "akola": ("Akola", "Maharashtra"), "latur": ("Latur", "Maharashtra"),
    "satara": ("Satara", "Maharashtra"), "sangli": ("Sangli", "Maharashtra"),
    "jalgaon": ("Jalgaon", "Maharashtra"), "ahmednagar": ("Ahmednagar", "Maharashtra"),
    # Delhi / NCR
    "delhi": ("Delhi", "Delhi"), "new delhi": ("New Delhi", "Delhi"),
    "delhi ncr": ("Delhi NCR", "Delhi"), "delhi-ncr": ("Delhi NCR", "Delhi"), "ncr": ("Delhi NCR", "Delhi"),
    "noida": ("Noida", "Uttar Pradesh"), "greater noida": ("Greater Noida", "Uttar Pradesh"),
    "noida extension": ("Noida", "Uttar Pradesh"),
    "gurugram": ("Gurugram", "Haryana"), "gurgaon": ("Gurugram", "Haryana"),
    "manesar": ("Manesar", "Haryana"), "faridabad": ("Faridabad", "Haryana"),
    "ghaziabad": ("Ghaziabad", "Uttar Pradesh"),
    # Tamil Nadu
    "chennai": ("Chennai", "Tamil Nadu"), "coimbatore": ("Coimbatore", "Tamil Nadu"),
    "madurai": ("Madurai", "Tamil Nadu"), "dindigul": ("Dindigul", "Tamil Nadu"),
    "tiruchirappalli": ("Tiruchirappalli", "Tamil Nadu"), "trichy": ("Tiruchirappalli", "Tamil Nadu"),
    "salem": ("Salem", "Tamil Nadu"), "hosur": ("Hosur", "Tamil Nadu"),
    # Telangana / Andhra Pradesh
    "hyderabad": ("Hyderabad", "Telangana"), "secunderabad": ("Secunderabad", "Telangana"),
    "maheshwaram": ("Maheshwaram", "Telangana"), "warangal": ("Warangal", "Telangana"),
    "visakhapatnam": ("Visakhapatnam", "Andhra Pradesh"), "vizag": ("Visakhapatnam", "Andhra Pradesh"),
    "vijayawada": ("Vijayawada", "Andhra Pradesh"), "tirupati": ("Tirupati", "Andhra Pradesh"),
    "guntur": ("Guntur", "Andhra Pradesh"), "nellore": ("Nellore", "Andhra Pradesh"),
    "kurnool": ("Kurnool", "Andhra Pradesh"),
    # West Bengal
    "kolkata": ("Kolkata", "West Bengal"), "howrah": ("Howrah", "West Bengal"),
    "durgapur": ("Durgapur", "West Bengal"), "haldia": ("Haldia", "West Bengal"),
    "barrackpore": ("Barrackpore", "West Bengal"), "bardhaman": ("Bardhaman", "West Bengal"),
    "burdwan": ("Bardhaman", "West Bengal"), "siliguri": ("Siliguri", "West Bengal"),
    "chinsurah": ("Chinsurah", "West Bengal"), "naihati": ("Naihati", "West Bengal"),
    "madhyamgram": ("Madhyamgram", "West Bengal"), "saltlake": ("Kolkata", "West Bengal"),
    "salt lake": ("Kolkata", "West Bengal"), "dinhata": ("Dinhata", "West Bengal"),
    # Rajasthan
    "jaipur": ("Jaipur", "Rajasthan"), "bagru": ("Bagru", "Rajasthan"),
    "jodhpur": ("Jodhpur", "Rajasthan"), "udaipur": ("Udaipur", "Rajasthan"),
    "kota": ("Kota", "Rajasthan"), "ajmer": ("Ajmer", "Rajasthan"),
    "alwar": ("Alwar", "Rajasthan"), "bikaner": ("Bikaner", "Rajasthan"),
    "bhilwara": ("Bhilwara", "Rajasthan"), "neemrana": ("Neemrana", "Rajasthan"),
    "bhiwadi": ("Bhiwadi", "Rajasthan"), "jaisalmer": ("Jaisalmer", "Rajasthan"),
    "barmer": ("Barmer", "Rajasthan"),
    # Gujarat
    "ahmedabad": ("Ahmedabad", "Gujarat"), "gandhinagar": ("Gandhinagar", "Gujarat"),
    "surat": ("Surat", "Gujarat"), "vadodara": ("Vadodara", "Gujarat"),
    "rajkot": ("Rajkot", "Gujarat"), "bharuch": ("Bharuch", "Gujarat"),
    "dahej": ("Dahej", "Gujarat"), "mundra": ("Mundra", "Gujarat"),
    "kutch": ("Kutch", "Gujarat"), "jamnagar": ("Jamnagar", "Gujarat"),
    "bhavnagar": ("Bhavnagar", "Gujarat"), "anand": ("Anand", "Gujarat"),
    "vapi": ("Vapi", "Gujarat"), "ankleshwar": ("Ankleshwar", "Gujarat"),
    # Kerala
    "cochin": ("Kochi", "Kerala"), "kochi": ("Kochi", "Kerala"),
    "ernakulam": ("Kochi", "Kerala"), "thiruvananthapuram": ("Thiruvananthapuram", "Kerala"),
    "trivandrum": ("Thiruvananthapuram", "Kerala"), "kozhikode": ("Kozhikode", "Kerala"),
    "calicut": ("Kozhikode", "Kerala"), "thrissur": ("Thrissur", "Kerala"),
    "kottayam": ("Kottayam", "Kerala"), "kollam": ("Kollam", "Kerala"),
    "palakkad": ("Palakkad", "Kerala"),
    # Madhya Pradesh
    "bhopal": ("Bhopal", "Madhya Pradesh"), "indore": ("Indore", "Madhya Pradesh"),
    "gwalior": ("Gwalior", "Madhya Pradesh"), "jabalpur": ("Jabalpur", "Madhya Pradesh"),
    "dewas": ("Dewas", "Madhya Pradesh"), "ujjain": ("Ujjain", "Madhya Pradesh"),
    "satna": ("Satna", "Madhya Pradesh"), "rewa": ("Rewa", "Madhya Pradesh"),
    # Uttarakhand / Himachal / J&K
    "roorkee": ("Roorkee", "Uttarakhand"), "dehradun": ("Dehradun", "Uttarakhand"),
    "haridwar": ("Haridwar", "Uttarakhand"), "rudrapur": ("Rudrapur", "Uttarakhand"),
    "haldwani": ("Haldwani", "Uttarakhand"), "shimla": ("Shimla", "Himachal Pradesh"),
    "baddi": ("Baddi", "Himachal Pradesh"), "srinagar": ("Srinagar", "Jammu and Kashmir"),
    "jammu": ("Jammu", "Jammu and Kashmir"),
    # Bihar / Jharkhand / Odisha / Chhattisgarh
    "patna": ("Patna", "Bihar"), "madhubani": ("Madhubani", "Bihar"),
    "muzaffarpur": ("Muzaffarpur", "Bihar"), "gaya": ("Gaya", "Bihar"),
    "bhagalpur": ("Bhagalpur", "Bihar"), "ranchi": ("Ranchi", "Jharkhand"),
    "jamshedpur": ("Jamshedpur", "Jharkhand"), "dhanbad": ("Dhanbad", "Jharkhand"),
    "bokaro": ("Bokaro", "Jharkhand"), "bhubaneswar": ("Bhubaneswar", "Odisha"),
    "cuttack": ("Cuttack", "Odisha"), "rourkela": ("Rourkela", "Odisha"),
    "raipur": ("Raipur", "Chhattisgarh"), "korba": ("Korba", "Chhattisgarh"),
    "bilaspur": ("Bilaspur", "Chhattisgarh"),
    # Northeast
    "guwahati": ("Guwahati", "Assam"), "shillong": ("Shillong", "Meghalaya"),
    "imphal": ("Imphal", "Manipur"), "agartala": ("Agartala", "Tripura"),
    "aizawl": ("Aizawl", "Mizoram"), "gangtok": ("Gangtok", "Sikkim"),
    "kohima": ("Kohima", "Nagaland"), "itanagar": ("Itanagar", "Arunachal Pradesh"),
    # Goa / UTs
    "goa": ("Goa", "Goa"), "mormugao": ("Mormugao", "Goa"), "panaji": ("Panaji", "Goa"),
    "puducherry": ("Puducherry", "Puducherry"), "pondicherry": ("Puducherry", "Puducherry"),
    "silvassa": ("Silvassa", "Dadra and Nagar Haveli and Daman and Diu"),
    # Punjab / Haryana
    "chandigarh": ("Chandigarh", "Chandigarh"), "mohali": ("Mohali", "Punjab"),
    "panchkula": ("Panchkula", "Haryana"), "ludhiana": ("Ludhiana", "Punjab"),
    "amritsar": ("Amritsar", "Punjab"), "jalandhar": ("Jalandhar", "Punjab"),
    "patiala": ("Patiala", "Punjab"), "bathinda": ("Bathinda", "Punjab"),
    "sonipat": ("Sonipat", "Haryana"), "panipat": ("Panipat", "Haryana"),
    "karnal": ("Karnal", "Haryana"), "hisar": ("Hisar", "Haryana"),
    "rewari": ("Rewari", "Haryana"),
    # Uttar Pradesh
    "lucknow": ("Lucknow", "Uttar Pradesh"), "kanpur": ("Kanpur", "Uttar Pradesh"),
    "agra": ("Agra", "Uttar Pradesh"), "varanasi": ("Varanasi", "Uttar Pradesh"),
    "prayagraj": ("Prayagraj", "Uttar Pradesh"), "allahabad": ("Prayagraj", "Uttar Pradesh"),
    "meerut": ("Meerut", "Uttar Pradesh"), "moradabad": ("Moradabad", "Uttar Pradesh"),
    "bareilly": ("Bareilly", "Uttar Pradesh"), "gorakhpur": ("Gorakhpur", "Uttar Pradesh"),
    "aligarh": ("Aligarh", "Uttar Pradesh"), "jhansi": ("Jhansi", "Uttar Pradesh"),
    "mathura": ("Mathura", "Uttar Pradesh"),
}

INDIAN_STATES = {
    "karnataka", "maharashtra", "tamil nadu", "telangana", "andhra pradesh",
    "west bengal", "rajasthan", "gujarat", "kerala", "madhya pradesh",
    "uttarakhand", "uttaranchal", "bihar", "goa", "punjab", "haryana",
    "uttar pradesh", "delhi", "chandigarh", "assam", "odisha", "orissa",
    "jharkhand", "chhattisgarh", "himachal pradesh", "jammu and kashmir",
    "jammu & kashmir", "ladakh", "manipur", "meghalaya", "mizoram",
    "nagaland", "sikkim", "tripura", "arunachal pradesh", "puducherry",
    "pondicherry", "dadra and nagar haveli", "daman and diu",
    "dadra and nagar haveli and daman and diu",
    "andaman and nicobar", "andaman and nicobar islands", "lakshadweep",
}

CITY_KEYS = list(CITY_STATE_MAP.keys())

HARD_FOREIGN_MARKERS = {
    "pk", "jp", "us", "usa", "u.s.", "u.s.a.", "united states", "america",
    "canada", "ontario", "quebec", "british columbia", "alberta", "manitoba",
    "saskatchewan", "nova scotia", "new brunswick", "ottawa",
    "uk", "united kingdom", "england", "scotland", "wales", "ireland",
    "germany", "france", "spain", "italy", "netherlands", "belgium",
    "sweden", "norway", "denmark", "finland", "poland", "switzerland",
    "austria", "portugal", "greece", "czechia", "czech republic", "hungary",
    "romania", "russia", "ukraine", "turkey", "australia", "new zealand",
    "singapore", "malaysia", "indonesia", "philippines", "thailand",
    "vietnam", "japan", "china", "hong kong", "taiwan", "south korea",
    "uae", "united arab emirates", "dubai", "abu dhabi", "saudi arabia",
    "riyadh", "qatar", "doha", "kuwait", "oman", "bahrain", "israel",
    "egypt", "cairo", "kenya", "nigeria", "south africa", "ghana",
    "tanzania", "uganda", "ethiopia", "rwanda", "brazil", "mexico",
    "argentina", "chile", "colombia", "peru", "bangladesh", "pakistan",
    "sri lanka", "nepal", "bhutan", "myanmar", "maldives", "afghanistan",
    "mauritius",
    # All 50 US states (prevents "Salt Lake, Utah" / "Salem, Oregon" / "Agra, Kansas" -> India)
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina",
    "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas",
    "utah", "vermont", "virginia", "washington", "west virginia",
    "wisconsin", "wyoming", "indianapolis",
    # Major non-India metros
    "san francisco", "san jose", "san diego", "los angeles", "boston",
    "chicago", "seattle", "austin", "denver", "atlanta", "houston", "dallas",
    "philadelphia", "miami", "london", "manchester", "paris", "berlin",
    "munich", "amsterdam", "brussels", "zurich", "geneva", "dublin", "madrid",
    "barcelona", "oslo", "lisbon", "warsaw", "prague", "vienna", "rome",
    "milan", "stockholm", "copenhagen", "helsinki", "toronto", "vancouver",
    "montreal", "sydney", "melbourne", "auckland", "nairobi", "lagos",
    "cape town", "johannesburg", "bangkok", "jakarta", "manila", "tokyo",
    "shanghai", "beijing", "seoul", "kuala lumpur",
}

REGION_MARKERS = {"europe", "eu", "emea", "apac", "latam", "americas", "global", "worldwide"}
_AMBIGUOUS_INDIAN_CITIES = {"hyderabad", "delhi", "new delhi", "salem", "agra", "salt lake", "saltlake"}
# Excludes "in" because it collides with India's ISO country code.
_FOREIGN_REGION_ABBRS = {
    "or", "ny", "on", "ca", "tx", "wa", "ut", "ks", "nj", "ma", "il", "ga",
    "fl", "pa", "oh", "va", "co", "az", "nc", "sc", "mi", "mn", "mo", "md",
    "wi", "bc", "qc", "ab", "mb", "sk", "ns", "nb",
}


def _compile_markers(markers):
    return re.compile(
        r"(?<!\w)(?:" + "|".join(re.escape(m) for m in sorted(markers, key=len, reverse=True)) + r")(?!\w)",
        re.IGNORECASE,
    )


# (?<!\w)...(?!\w) handles markers ending in punctuation like "u.s." / "u.s.a."
_ANY_FOREIGN_RE = _compile_markers(HARD_FOREIGN_MARKERS | REGION_MARKERS)
INDIA_TOKEN_RE = re.compile(r"(?<!\w)india(?!\w)", re.IGNORECASE)
_NEGATED_INDIA_RE = re.compile(r"\b(?:not|outside|non|ex(?:cluding)?)[\s-]+india\b", re.IGNORECASE)
_NEGATED_REMOTE_RE = re.compile(r"\b(?:not|non|no)[\s-]+remote\b", re.IGNORECASE)
REMOTE_RE = re.compile(r"\b(?:remote|work\s*from\s*home|wfh)\b", re.IGNORECASE)
_WORK_MODE_QUALIFIERS_RE = re.compile(r"\b(?:hybrid|on[\s-]?site|full[\s-]?time|part[\s-]?time|ist)\b", re.IGNORECASE)

LOCATION_NOISE_PATTERNS = (
    r"\bhub\b", r"\bregistered office\b", r"\bcorporate\b", r"\br&d centre\b",
    r"\bhead office\b", r"\bbranch\b", r"\bunit\s*\d*\b", r"\bmall\b",
)

LOCATION_PROMPT_TEMPLATE = """You are a location normalization engine.

Normalize the input into ONE of these formats, and output ONLY the result on a single line — no explanation:

1. Single city: City, State, Country
2. Multiple cities, same country: City1, City2, Country
3. Remote with country/region: Remote, Country
4. If not a real, identifiable place: UNKNOWN

Input: {location}
Output:"""


def _is_missing(val) -> bool:
    if val is None:
        return True
    if isinstance(val, float) and val != val:  # NaN check without importing pandas
        return True
    return str(val).strip().lower() in ("", "nan", "none", "null")


def clean_location(text) -> str:
    if _is_missing(text):
        return ""
    t = str(text).strip()
    t = re.sub(r"\.\.\+\s*\d+", "", t)
    t = re.sub(r"\(\s*([^)]*)\s*\)", lambda m: f", {m.group(1)}" if m.group(1).strip() else "", t)
    t = re.sub(r"\b\d+\s*/\s*\d+\b|\b\d+\s*mw\b", "", t, flags=re.IGNORECASE)
    t = re.sub(r"sector[-\s]*\d+[a-z]*", "", t, flags=re.IGNORECASE)
    for pat in LOCATION_NOISE_PATTERNS:
        t = re.sub(pat, "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*-\s*$", "", t)
    t = re.sub(r",\s*,+", ",", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip(" ,-")


def split_fragments(text: str) -> list[str]:
    return [f.strip() for f in re.split(r"[,;/|]|\s+-\s+", text) if f.strip()]


def lookup_city(fragment: str, score_cutoff=90):
    frag = fragment.strip().lower()
    if not frag:
        return None
    if frag in CITY_STATE_MAP:
        return CITY_STATE_MAP[frag]
    match = process.extractOne(frag, CITY_KEYS, scorer=fuzz.ratio, score_cutoff=score_cutoff)
    if match:
        matched_key = match[0]
        if min(len(frag), len(matched_key)) / max(len(frag), len(matched_key)) < 0.7:
            return None
        return CITY_STATE_MAP[matched_key]
    return None


def _is_bare_remote(text: str) -> bool:
    stripped = _NEGATED_REMOTE_RE.sub("", text)
    if not REMOTE_RE.search(stripped):
        return False
    remainder = REMOTE_RE.sub("", stripped)
    remainder = _WORK_MODE_QUALIFIERS_RE.sub("", remainder)
    return not re.sub(r"[\s,;/|()\-]+", "", remainder)


def _is_hard_foreign_fragment(frag: str, allow_region_abbr: bool = False) -> bool:
    norm = frag.strip().lower()
    if not norm:
        return False
    bare = norm.rstrip(".")
    if norm in HARD_FOREIGN_MARKERS or bare in HARD_FOREIGN_MARKERS:
        return True
    return allow_region_abbr and bare in _FOREIGN_REGION_ABBRS


def _has_conflicting_foreign_fragment(fragments: list[str], saw_india: bool) -> bool:
    if saw_india:
        return False
    return any(_is_hard_foreign_fragment(f) for f in fragments)


def _expand_hyphenated_fragments(fragments: list[str]) -> list[str]:
    out = []
    for frag in fragments:
        low = frag.lower()
        if low in CITY_STATE_MAP or low in INDIAN_STATES or "-" not in frag:
            out.append(frag)
            continue
        parts = [p.strip() for p in frag.split("-") if p.strip()]
        if len(parts) == 2:
            p0, p1 = parts[0].lower(), parts[1].lower()
            if REMOTE_RE.fullmatch(p0) or REMOTE_RE.fullmatch(p1):
                out.extend(parts)
                continue
            if (p0 in CITY_STATE_MAP or p0 in INDIAN_STATES) and (p1 in CITY_STATE_MAP or p1 in INDIAN_STATES):
                out.extend(parts)
                continue
        out.append(frag)
    return out


def standardize_location_offline(cleaned: str) -> tuple[str, bool]:
    if not cleaned:
        return "", True
    cleaned_no_neg_remote = _NEGATED_REMOTE_RE.sub("", cleaned)
    if _is_bare_remote(cleaned):
        return "Remote", True

    is_remote = bool(REMOTE_RE.search(cleaned_no_neg_remote))
    fragments = _expand_hyphenated_fragments(split_fragments(cleaned_no_neg_remote))
    saw_india = any(f.lower() == "india" for f in fragments)
    if _has_conflicting_foreign_fragment(fragments, saw_india):
        return "", False

    found_cities = []
    found_states = []
    for frag in fragments:
        low = frag.lower()
        if REMOTE_RE.fullmatch(low):
            continue
        if low == "india":
            continue
        if low in INDIAN_STATES and low not in CITY_STATE_MAP:
            title_state = frag.title()
            if title_state not in found_states:
                found_states.append(title_state)
            continue
        result = lookup_city(frag)
        if result and result[0] not in [c for c, _ in found_cities]:
            found_cities.append(result)

    if not found_cities:
        if found_states:
            base = f"{', '.join(found_states[:2])}, India"
            return (f"Remote, {base}" if is_remote else base), True
        if saw_india:
            if is_remote:
                return "Remote, India", True
            if len([f for f in fragments if not REMOTE_RE.fullmatch(f)]) == 1:
                return "India", True
        # Non-India remote like "Remote, Madrid" must NOT collapse to "Remote".
        return "", False

    if len(found_cities) == 1:
        city, state = found_cities[0]
        base = f"{city}, India" if city.lower() == state.lower() else f"{city}, {state}, India"
        return (f"Remote, {base}" if is_remote else base), True

    states = {s for _, s in found_cities}
    city_names = [c for c, _ in found_cities[:2]]
    if len(states) == 1:
        state = found_cities[0][1]
        dedup_cities = [c for c in city_names if c.lower() != state.lower()] or [city_names[0]]
        base = f"{', '.join(dedup_cities)}, {state}, India"
    else:
        base = f"{', '.join(city_names)}, India"
    return (f"Remote, {base}" if is_remote else base), True


def post_process_location(llm_output: str) -> str:
    """Deduplicate and format as 'City, State, Country' or 'City1, City2, Country'."""
    if not llm_output:
        return ""
    text = llm_output.strip().strip(",").strip()
    if text.upper() == "UNKNOWN":
        return ""

    seen = set()
    parts = []
    for raw in text.split(","):
        p = raw.strip()
        if not p or p.lower() in seen:
            continue
        seen.add(p.lower())
        parts.append(p)
    if not parts:
        return ""
    if len(parts) <= 3:
        return ", ".join(parts)
    country = parts[-1]
    cities = [p for p in parts[:-1] if p.lower() != country.lower()]
    return f"{', '.join(cities[:2])}, {country}"


def _structured_foreign_location(raw):
    """Recognize the country suffix emitted by smart_location before fuzzy matching."""
    code = re.search(r" \(([A-Z]{2})\)$", raw)
    if not code or code[1] == "IN":
        return None
    country = pycountry.countries.get(alpha_2=code[1])
    place = raw[:code.start()]
    if country and (place == country.name or place.endswith(", " + country.name)):
        return place
    return None


def standardize_location(raw_location, llm_complete=None, cache=None, fallback_to_title=True) -> str:
    if _is_missing(raw_location):
        return ""
    raw_str = str(raw_location).strip()
    foreign = _structured_foreign_location(raw_str)
    if foreign:
        return foreign
    raw_lower = raw_str.lower()
    cleaned = clean_location(raw_str)
    if not cleaned:
        if _is_bare_remote(raw_lower):
            return "Remote"
        if "head office" in raw_lower:
            return "Head Office"
        return ""

    key = cleaned.lower()
    if cache is not None and key in cache:
        return cache[key]

    result, resolved = standardize_location_offline(cleaned)
    if resolved:
        if cache is not None:
            cache[key] = result
        return result

    if llm_complete is None:
        return cleaned if fallback_to_title else ""

    raw_result = llm_complete(LOCATION_PROMPT_TEMPLATE.format(location=cleaned))
    if raw_result is None:
        # Don't permanently cache transient LLM failures.
        return cleaned if fallback_to_title else ""

    first_line = raw_result.split("\n")[0]
    result = post_process_location(first_line)
    if not result:
        result = cleaned if fallback_to_title else ""
    if cache is not None:
        cache[key] = result
    return result


def offline_india_check(raw_location: str) -> bool | None:
    """Return True/False/None from raw location text.

    Negated India phrases return False. Ambiguous homonyms ("Hyderabad, Pakistan",
    "Salem, OR", "Delhi, NY") and mixed foreign pairs without an explicit "India"
    token ("Bengaluru, UK", "Pune | Berlin") yield to hard foreign fragments.
    """
    if _is_missing(raw_location):
        return False
    if _structured_foreign_location(str(raw_location).strip()):
        return False
    low = str(raw_location).strip().lower()
    if not low:
        return False

    if _NEGATED_INDIA_RE.search(low):
        return False
    if INDIA_TOKEN_RE.search(low):
        return True

    fragments = _expand_hyphenated_fragments(split_fragments(re.sub(r"[()]", ", ", low)))
    norm_frags = [f.strip().lower() for f in fragments]
    # Explicit foreign country codes on city/state pairs override homonyms.
    if norm_frags and norm_frags[-1] in {"pk", "jp"}:
        return False
    has_ambiguous_india = any(f in _AMBIGUOUS_INDIAN_CITIES for f in norm_frags)
    if any(_is_hard_foreign_fragment(f, allow_region_abbr=has_ambiguous_india) for f in norm_frags):
        return False

    has_unambiguous_india = any(
        (f in INDIAN_STATES or f in CITY_STATE_MAP) and f not in _AMBIGUOUS_INDIAN_CITIES
        for f in norm_frags
    )
    if has_unambiguous_india:
        return True

    if has_ambiguous_india:
        return True

    if _ANY_FOREIGN_RE.search(low):
        return False

    for frag in norm_frags:
        if lookup_city(frag, score_cutoff=95):
            return True
    if _is_bare_remote(low):
        return False
    return None


def is_india_location(raw_location, llm_complete=None, cache=None) -> bool:
    """Check strictly on raw location text before standardization; fail closed on outage."""
    if _is_missing(raw_location):
        return False
    key = str(raw_location).strip().lower()
    if cache is not None and key in cache:
        return cache[key]

    offline = offline_india_check(raw_location)
    if offline is not None:
        if cache is not None:
            cache[key] = offline
        return offline

    if llm_complete is None:
        return False

    prompt = (
        "Is this job location physically inside India? "
        "Remote with no country = False; Remote outside India = False; unclear = False.\n"
        f'Location: "{raw_location}"\n'
        "Answer ONLY True or False."
    )
    answer = llm_complete(prompt, system="Return ONLY True or False.")
    matches = re.findall(r"\b(true|false)\b", (answer or "").lower())
    if not matches:
        # Fail closed so outages never publish foreign jobs; publish() retries skipped rows next run.
        print(f"::warning::India check inconclusive for '{raw_location}'; skipping for this run.")
        return False
    result = matches[-1] == "true"
    if cache is not None:
        cache[key] = result
    return result


def generate_slug(job_title, company_name) -> str | None:
    def slugify(text):
        if _is_missing(text):
            return ""
        return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")

    if _is_missing(job_title):
        return None
    comp = slugify(company_name) or "unknown"
    title = slugify(job_title) or "job"
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"{title}-at-{comp}-{suffix}"


def clean_utm_url(url):
    if _is_missing(url) or not str(url).startswith("http"):
        return url
    try:
        parsed = urlparse(str(url))
        if parsed.hostname and parsed.hostname.lower() == PIXEL_EXCEPTION_DOMAIN:
            return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        existing_keys = {k.lower() for k, _ in pairs}
        for k, v in UTM_PARAMS.items():
            if k not in existing_keys:
                pairs.append((k, v))
        return urlunparse((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            urlencode(pairs),
            parsed.fragment,
        ))
    except Exception:
        return url


_EXP_YEARS_RE = re.compile(
    r"(?<![\d.,/\-–])\b(?P<low>\d{1,2})"
    r"(?:\s*(?:[-–—]|to)\s*(?P<high>\d{1,2}))?\s*(?P<plus>\+)?\s*"
    r"(?:years?|yrs?)\b[’']?",
    re.IGNORECASE,
)
_EXP_MOD_STOP = r"(?:about|ago|delivering|providing|creating|building|offering|with|has|have|had|was|were|in|for|of|the|a|an)"
_EXP_AFTER_RE = re.compile(
    rf"^\s*(?:of\s+)?(?:(?!{_EXP_MOD_STOP}\b)[a-z][a-z0-9&/+.-]*\s+){{0,3}}"
    r"(?:experience|exp\b)",
    re.IGNORECASE,
)
_EXP_BEFORE_REQ_RE = re.compile(
    r"\b(?:overall |work |relevant )?experience\s*(?:of\s*|[:\-]\s*)$"
    r"|\bexperience\s*[:\-]\s*(?:minimum|min\.?|at\s+least)\s*(?:of\s+)?$",
    re.IGNORECASE,
)
_EXP_MIN_QUAL_RE = re.compile(r"\b(?:minimum|min\.?|at\s+least)\s+(?:of\s+)?$", re.IGNORECASE)
_EXP_AFTER_DOMAIN_RE = re.compile(
    r"^\s+(?:in\s+(?!the\s+industry\b)|with|working|managing|leading|building|developing|designing|hands-on)\b"
    r"|^\s*(?:[,.;!\n]|$)",
    re.IGNORECASE,
)
_EXP_BAD_BEFORE_RE = re.compile(
    r"\b(?:company|firm|organization|organisation|group|business|established|founded|history|legacy|heritage|"
    r"serving|operating|celebrating|for over|for the past|"
    r"(?:our\s+(?:company|team|firm)|we)\s+(?:have|has|brings?|offers?|(?:were\s+)?founded)|"
    r"we've|combined|collective|over the last|next|past|up to|under|maximum|less than|"
    r"contract|bond|lock[\s-]?in|warranty|guarantee|notice|lease|tenure|commitment)\b[^.!?\n]*$",
    re.IGNORECASE,
)
_EXP_BAD_AFTER_RE = re.compile(r"\b(?:preferred|optional|desirable|a plus)\b", re.IGNORECASE)


def extract_experience_from_description(source) -> tuple[int | None, int | None]:
    """Conservatively extract a unique candidate (min_years, max_years) from a JD."""
    if _is_missing(source):
        return None, None
    text = str(source)
    if "<" in text:
        text = re.sub(r"(?is)<(?:script|style|noscript|template)[^>]*>.*?</(?:script|style|noscript|template)>", " ", text)
        text = re.sub(r"(?i)</?(?:p|div|br|li|tr|td|th|h[1-6])\b[^>]*>", "\n", text)
        text = _html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.split(
        r"(?im)^\s*(?:job description|responsibilities)\s*$", text, maxsplit=1
    )[-1]
    choices = set()
    for match in _EXP_YEARS_RE.finditer(text):
        before = text[max(0, match.start() - 100) : match.start()].lower()
        after = text[match.end() : match.end() + 100]
        if _EXP_BAD_BEFORE_RE.search(before):
            continue
        has_exp_context = bool(
            _EXP_AFTER_RE.search(after) or _EXP_BEFORE_REQ_RE.search(before)
        )
        has_min_context = bool(
            _EXP_MIN_QUAL_RE.search(before) and _EXP_AFTER_DOMAIN_RE.search(after)
        )
        if not (has_exp_context or has_min_context):
            continue
        clause = re.split(r"\n|[.!?](?:\s|$)", after, maxsplit=1)[0]
        if _EXP_BAD_AFTER_RE.search(clause):
            continue
        low = int(match["low"])
        high = int(match["high"]) if match["high"] else None
        if low > 40 or (high is not None and not low <= high <= 40):
            continue
        # "8–12+" specifies no hard upper bound.
        choices.add((low, None if match["plus"] else high))
    return choices.pop() if len(choices) == 1 else (None, None)


def calculate_experience_string(min_exp, max_exp) -> str | None:
    has_min, has_max = not _is_missing(min_exp), not _is_missing(max_exp)
    if not has_min and not has_max:
        return None
    try:
        mn = int(float(min_exp)) if has_min else 0
        mx = int(float(max_exp)) if has_max else 0
    except (ValueError, TypeError):
        return None
    if mn < 0 or mx < 0:
        return None
    if mn == 0 and mx == 0:
        return "0 years" if has_min and has_max else None
    if mx > mn:
        return f"{mn}-{mx} years"
    return f"{mn}+ years"
