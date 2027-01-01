import os
from pathlib import Path
import re
import sys

from dotenv import load_dotenv
from supabase import Client, create_client

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from location_utils import (
    calculate_experience_string,
    clean_utm_url,
    generate_slug,
    is_india_location,
    standardize_location,
)
from job_quality import title_department
from publishing import Enrichment, clean_company_website, publish
from scraper_utils import is_sustainability_title, normalize_job_type, vehicle_finance_title

load_dotenv()

SOURCE_TABLE = "jobs_sustain"
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

enrichment = Enrichment()
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

LOCATION_CACHE = {}
INDIA_LOCATION_CACHE = {}
_STD_LOC_MEMO = {}
_embedder = None
_category_embeddings = None

GENERIC_DEPARTMENTS = {
    "", "na", "n/a", "none", "null", "other", "others", "general",
    "default", "all", "corporate", "operations", "engineering", "pv",
}

KEYWORD_RULES = [
    (r"\b(ehs|hse|hsse|s\.?h\.?e\.?\s+(?:manager|officer|engineer|lead|specialist|coordinator|executive|director)|environmental\s+health|occupational\s+health|safety\s+(?:officer|engineer|manager)\s+.*(?:ehs|hse|env|plant|site)|health\s+and\s+safety)\b", "EHS / HSE (Environmental Health & Safety)"),
    (r"\b(gri|sasb|tcfd|csrd|brsr|issb|tnfd|sbti|esg\s+(?:reporting|compliance|audit)|sustainability\s+(?:reporting|audit)|(?:carbon|ghg|environmental|energy|ehs)\s+(?:reporting|audit)|lca|life\s+cycle\s+assessment)\b", "Environmental, ESG & Sustainability"),
    (r"\b(climate\s+data|esg\s+data|esg\s+(?:analyst|analytics)|sustainability\s+(?:analyst|data)|climate\s+analytics|gis|geospatial)\b", "Climate Data & ESG Analytics"),
    (r"\b(solar|photovoltaic|rooftop|distributed\s+energy|microgrid|pv\s+(?:design|engineer\w*|project\w*|module\w*|panel\w*|plant\w*|system\w*|array\w*|site\w*|analyst|technician|operation\w*|o&m|developer|power|energy|installation|commissioning|cell\w*|utility|inverter\w*))\b", "Solar & Distributed Energy"),
    (r"\b(renewable|clean\s*tech|wind|geothermal|biomass|biogas|hydrogen|hydropower|bess|battery\s+storage|ev|electric\s+vehicle)\b", "Renewable Energy & Clean Tech"),
    (r"\b(climate\s+finance|impact\s+investing|green\s+bonds|esg\s+investing|sustainable\s+finance)\b", "Climate Finance & Impact Investing"),
    (r"\b(sustainable\s+(?:supply\s+chain|procurement|sourcing|logistics)|scope\s+3)\b", "Sustainable Supply Chain"),
    (r"\b(green\s+building|leed|breeam|sustainable\s+infrastructure|energy\s+efficiency)\b", "Green Engineering & Sustainable Infrastructure"),
    (r"\b(wastewater|hydrology|hydrogeology|desalination|effluent|water\s+(?:management|treatment|stewardship|resources?|conservation|quality))\b", "Water & Wastewater Management"),
    (r"\b(ecology|ecological|ecologists?|biodiversity|conservation|wildlife|forestry|marine\s+biology|zoology)\b", "Ecology & Biodiversity"),
    (r"\b(carbon|ghg|greenhouse\s+gas|net\s*zero|decarbonization|emissions|climate\s+action)\b", "Climate & Carbon Management"),
    (r"\b(climate\s+(?:education|literacy)|sustainability\s+(?:education|training)|capacity\s+building)\b", "Climate Education & Skilling"),
    (r"\b(waste\s+management|circular\s+economy|pollution|remediation|environmental\s+(?:scientist|consultant|manager|planner|engineer))\b", "Environmental Management"),
    (r"\b(sustainability|esg|environmental\s*(?:&|and|,)?\s*social|corporate\s+responsibility|csr)\b", "Environmental, ESG & Sustainability"),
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
    "Climate Education & Skilling",
]


def _get_embedder():
    global _embedder, _category_embeddings
    if _embedder is None:
        from sentence_transformers import SentenceTransformer

        _embedder = SentenceTransformer("all-MiniLM-L6-v2")
        _category_embeddings = _embedder.encode(CATEGORIES, convert_to_tensor=True)
    return _embedder, _category_embeddings


def classify_department(text):
    if text is None or (isinstance(text, float) and text != text) or not str(text).strip():
        return "Unclassified", "empty", None

    text_clean = str(text).strip().lower()
    if vehicle_finance_title(text_clean):
        return "Unclassified", "vehicle_finance", None
    for pattern, category in KEYWORD_RULES:
        if re.search(pattern, text_clean, re.IGNORECASE):
            return category, "keyword", None

    import torch
    from sentence_transformers import util

    embedder, category_embeddings = _get_embedder()
    emb = embedder.encode(text_clean, convert_to_tensor=True)
    scores = util.cos_sim(emb, category_embeddings)[0]
    idx = torch.argmax(scores).item()
    top_score = scores[idx].item()
    second_score = torch.topk(scores, 2).values[1].item()
    if top_score >= 0.40 and top_score - second_score >= 0.04:
        return CATEGORIES[idx], "embedding", round(top_score, 3)
    return "Unclassified", "low_confidence", round(top_score, 3)


def map_department(text):
    return classify_department(text)[0]


def _to_int_or_none(val):
    if val is None or (isinstance(val, float) and val != val):
        return None
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return None


def _clean_val(val):
    if val is None or (isinstance(val, float) and val != val):
        return None
    return val


def extract_company_data(row):
    defaults = {"name": "Unknown", "homepage_url": None, "logo_file_name": None, "description": None}
    comp = row.get("companies_sustain")
    if isinstance(comp, list):
        comp = comp[0] if comp else None
    if not isinstance(comp, dict):
        return defaults
    return {
        "name": comp.get("company_name") or "Unknown",
        "homepage_url": comp.get("company_url"),
        "logo_file_name": comp.get("logo_file_name"),
        "description": comp.get("description"),
    }


def classify_job_department(row):
    title = _clean_val(row.get("title"))
    if title is not None and vehicle_finance_title(str(title)):
        return "Unclassified", "vehicle_finance", "title", None
    direct = title_department(row.get("title"))
    if direct:
        return direct, "keyword", "title", None
    dept = _clean_val(row.get("department"))
    if dept is not None and str(dept).strip().lower() not in GENERIC_DEPARTMENTS:
        if vehicle_finance_title(str(dept)):
            if title is not None and is_sustainability_title(str(title)):
                title_cat, title_method, title_score = classify_department(title)
                if title_cat != "Unclassified":
                    return title_cat, title_method, "title", title_score
            return "Unclassified", "vehicle_finance", "department", None
        category, method, score = classify_department(dept)
        if category != "Unclassified":
            return category, method, "department", score
        if title is not None and str(title).strip():
            title_cat, title_method, title_score = classify_department(title)
            if title_cat != "Unclassified":
                return title_cat, title_method, "title", title_score
        return "Unclassified", method, "department", score
    if title is None or not str(title).strip():
        return "Unclassified", "empty", None, None
    category, method, score = classify_department(title)
    return category, method, "title", score


def extract_dedup_meta(row):
    comp_data = extract_company_data(row)
    return {
        "company_name": comp_data["name"],
        "company_website": comp_data["homepage_url"],
        "title": _clean_val(row.get("title")),
        "location": _clean_val(row.get("location")),
        "job_url": _clean_val(row.get("job_url")),
    }


def standardize_dedup_meta(row):
    raw_location = row.get("location")
    if not is_india_location(
        raw_location, llm_complete=enrichment.complete, cache=INDIA_LOCATION_CACHE
    ):
        return None
    meta = extract_dedup_meta(row)
    std_loc = standardize_location(
        raw_location, llm_complete=enrichment.complete, cache=LOCATION_CACHE
    )
    if row.get("id") is not None:
        _STD_LOC_MEMO[row["id"]] = (raw_location, std_loc)
    meta["location"] = std_loc
    return meta


def build_row(row):
    comp_data = extract_company_data(row)
    company_name = comp_data["name"]
    if str(company_name or "").strip().casefold() in {"", "unknown"}:
        _STD_LOC_MEMO.pop(row.get("id"), None)
        return {"skip_reason": "missing_company"}
    raw_location = row.get("location")
    memo = _STD_LOC_MEMO.pop(row.get("id"), None)
    if memo is not None and memo[0] == raw_location:
        standardized_location = memo[1]
    else:
        # Filter on raw location before standardization so non-India rows never spend Groq calls
        # or bypass the filter via a collapsed "Remote" string.
        if not is_india_location(raw_location, llm_complete=enrichment.complete, cache=INDIA_LOCATION_CACHE):
            return None
        standardized_location = standardize_location(
            raw_location, llm_complete=enrichment.complete, cache=LOCATION_CACHE
        )
    generated_description = enrichment.description(row["original_description"])
    if not generated_description:
        return {"generated_description": ""}
    mapped_department, dept_method, dept_source, dept_score = classify_job_department(row)
    enrichment.department_meta = {
        "dept_method": dept_method,
        "dept_source": dept_source,
        "dept_score": dept_score,
    }
    min_e = _to_int_or_none(row.get("min_exp"))
    max_e = _to_int_or_none(row.get("max_exp"))

    return {
        "job_id": int(row["id"]),
        "source_table": SOURCE_TABLE,
        "company_name": company_name,
        "company_website": clean_company_website(comp_data["homepage_url"]),
        "job_url": clean_utm_url(row.get("job_url")),
        "title": _clean_val(row.get("title")),
        "published_at": row["published_date"],
        "min_ex": min_e,
        "max_ex": max_e,
        "location": standardized_location,
        "job_type": normalize_job_type(row.get("job_type"), default="Full Time"),
        "logo_file": _clean_val(comp_data["logo_file_name"]),
        "internal_slug": generate_slug(row.get("title"), company_name),
        "generated_description": generated_description,
        "company_description": _clean_val(comp_data["description"]),
        "department": mapped_department,
        "industry": _clean_val(row.get("industry")),
        "experience_range": calculate_experience_string(min_e, max_e),
        "is_synced": False,
    }


def run_pipeline():
    _STD_LOC_MEMO.clear()
    return publish(
        supabase,
        SOURCE_TABLE,
        "*, companies_sustain(company_name, company_url, logo_file_name, description)",
        enrichment,
        build_row,
        extract_meta=extract_dedup_meta,
        standardize_meta=standardize_dedup_meta,
    )


if __name__ == "__main__":
    run_pipeline()
