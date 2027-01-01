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
    standardize_location,
)
from job_quality import security_role, title_department
from publishing import Enrichment, clean_company_website, publish
from scraper_utils import normalize_job_type

load_dotenv()

SOURCE_TABLE = "jobs"
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

enrichment = Enrichment()
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

LOCATION_CACHE = {}
_STD_LOC_MEMO = {}
_embedder = None
_category_embeddings = None

GENERIC_DEPARTMENTS = {"", "na", "n/a", "none", "null", "other", "others", "general", "default", "all", "corporate"}

KEYWORD_RULES = [
    (r"\b(qa|qc|quality\s+(?:analyst|assurance|control|engineer)|test\s+engineer|testing|validation\s+engineer|quality\s+&.*business\s+excellence)\b", "Quality Assurance & Testing"),
    (r"\b(data\s+scientist|machine\s+learning|ml\s+(?:engineer|researcher)|ai\s+(?:engineer|researcher)|artificial\s+intelligence|computer\s+vision|image\s+(?:processing|analyst|analysis)|imagery\s+analyst|data\s+analyst)\b", "Data Science & AI/ML"),
    (r"\b(space|satellite|mission\s+(?:operations|planning|system|design|engineer)|geospatial|flight\s+software|ground\s+software|avionics|spaceborne|mission\s+design|satellite\s+constellations)\b", "Space & Satellite Systems"),
    (r"\b(solar|photovoltaic|pv|renewable\s+energy|rooftop|o&m\s+engineer.*solar|wind\s+&.*solar)\b", "Renewable Energy & Solar"),
    (r"\b(bess|battery|energy\s+storage|cell\s+engineer|cell\s+&.*algorithms)\b", "Energy Storage & Battery Systems"),
    (r"\b(ev|electric\s+vehicle|charger|charging\s+infrastructure|powertrain|vehicle\s+integration)\b", "Electric Vehicles & Charging Infrastructure"),
    (r"\b(software\s+(?:engineer|developer|integration)|backend|frontend|full\s+stack|devops|sde|python|node\.js|\.net|java|android|ios|flutter|react|angular|golang|sql|postgre|cloud\s+(?:engineer|architect|devops|infrastructure)|mobile\s+(?:app|developer|engineer)|ui\s+engineer|etl)\b", "Software Engineering"),
    (r"\b(hardware|electronics|pcb|embedded|firmware|power\s+electronics)\b", "Hardware & Electronics Engineering"),
    (r"\b(o&m|operations\s+and\s+maintenance|maintenance|field\s+service)\b", "Energy Operations & Maintenance"),
    (r"\b(environmental|sustainability|esg|climate|carbon|net[\s-]?zero|decarboni[sz]\w*|ghg|greenhouse\s+gas|emissions?|csrd|brsr|tcfd|tnfd|issb|sbti|gri|cdp|sasb|cbam|lca|life[\s-]?cycle\s+assessment|waste|ehs|csr|corporate\s+responsibility)\b", "Environmental, ESG & Sustainability"),
    (r"\b(power\s+system|substation|grid|electrical\s+system)\b", "Power Systems & Grid"),
    (r"\b(agri|agriculture|crop|agriculturist)\b", "Agriculture & AgriTech"),
    (r"\b(bim|cad|draftsman|structural\s+design|civil|mep)\b", "Green Building & Engineering"),
    (r"\b(technical\s+sales|sales\s+engineer|sales|business\s+development|account\s+manager)\b", "Sales & Business Development"),
    (r"\b(engineer|technical|scada|commissioning|robotics)\b", "Engineering & Technical Solutions"),
    (r"\b(field\s+(?:engineer|technician)|installation|electrician)\b", "Field Operations & Installation"),
    (r"\b(it\s+support|network|system\s+admin|erp|sap)\b", "IT & Systems"),
    (r"\b(project\s+manager|program\s+manager|pmo)\b", "Project & Program Management"),
    (r"\b(product\s+manager|product\s+owner)\b", "Product Management"),
    (r"\b(marketing|seo|brand|content)\b", "Marketing & Communications"),
    (r"\b(customer\s+support|customer\s+success)\b", "Customer Success & Support"),
    (r"\b(operations|supply\s+chain|logistics|warehouse|procurement)\b", "Operations & Supply Chain"),
    (r"\b(finance|accounting|auditor|tax|investment\s+analyst|valuation\s+analyst|asset\s+management)\b", "Finance & Accounting"),
    (r"\b(hr|human\s+resources|talent|recruiter|trainer)\b", "Human Resources & Talent"),
    (r"\b(legal|compliance|risk|lawyer)\b", "Legal, Compliance & Risk"),
    (r"\b(designer|ui\/ux|graphic|creative)\b", "Design & Creative"),
    (r"\b(research|r&d|innovation|lab)\b", "Research & Development"),
    (r"\b(admin|office\s+(?:manager|assistant|admin)|executive\s+assistant)\b", "Administration & Operations Support"),
    (r"\b(intern|trainee|fresher)\b", "Internships & Early Career"),
    (r"\b(manager|director|head|vp|chief|lead)\b", "Executive, Management, & Leadership"),
]

CATEGORIES = [
    "Sales & Business Development", "Engineering & Technical Solutions",
    "Operations & Supply Chain", "Finance & Accounting",
    "Human Resources & Talent", "Marketing & Communications",
    "Customer Success & Support", "Project & Program Management",
    "Renewable Energy & Solar", "Energy Storage & Battery Systems",
    "Electric Vehicles & Charging Infrastructure",
    "Environmental, ESG & Sustainability", "Agriculture & AgriTech",
    "Green Building & Engineering", "Energy Operations & Maintenance",
    "Power Systems & Grid", "Executive, Management, & Leadership",
    "Administration & Operations Support", "Internships & Early Career",
    "Quality Assurance & Testing", "Legal, Compliance & Risk",
    "Design & Creative", "Field Operations & Installation",
    "Space & Satellite Systems", "Research & Development",
    "Software Engineering", "Data Science & AI/ML",
    "Product Management", "IT & Systems",
    "Hardware & Electronics Engineering",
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


def _first_if_list(x):
    if isinstance(x, list):
        return x[0] if x else None
    return x


def extract_company_data(row):
    defaults = {"name": "Unknown", "homepage_url": None, "logo_file_name": None, "description": None}
    scrapes = _first_if_list(row.get("scrapes"))
    if not isinstance(scrapes, dict):
        return defaults
    ats = _first_if_list(scrapes.get("ats_website"))
    if not isinstance(ats, dict):
        return defaults
    comp = _first_if_list(ats.get("companies"))
    if not isinstance(comp, dict):
        return defaults
    return {
        "name": comp.get("name") or "Unknown",
        "homepage_url": comp.get("homepage_url"),
        "logo_file_name": comp.get("logo_file_name"),
        "description": comp.get("description"),
    }


def classify_job_department(row):
    if security_role(row.get("title"), row.get("department")):
        source = "title" if security_role(row.get("title")) else "department"
        return "IT & Systems", "keyword", source, None
    direct = title_department(row.get("title"))
    if direct:
        return direct, "keyword", "title", None
    dept = _clean_val(row.get("department"))
    if dept is not None and str(dept).strip().lower() not in GENERIC_DEPARTMENTS:
        category, method, score = classify_department(dept)
        if category != "Unclassified":
            return category, method, "department", score
        title = _clean_val(row.get("title"))
        if title is not None and str(title).strip():
            title_cat, title_method, title_score = classify_department(title)
            if title_cat != "Unclassified":
                return title_cat, title_method, "title", title_score
        return "Unclassified", method, "department", score
    title = _clean_val(row.get("title"))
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
    meta = extract_dedup_meta(row)
    std_loc = standardize_location(
        row.get("location"), llm_complete=enrichment.complete, cache=LOCATION_CACHE
    )
    if row.get("id") is not None:
        _STD_LOC_MEMO[row["id"]] = (row.get("location"), std_loc)
    meta["location"] = std_loc
    return meta


def build_row(row):
    comp_data = extract_company_data(row)
    company_name = comp_data["name"]
    if str(company_name or "").strip().casefold() in {"", "unknown"}:
        _STD_LOC_MEMO.pop(row.get("id"), None)
        return {"skip_reason": "missing_company"}
    generated_description = enrichment.description(row["original_description"])
    if not generated_description:
        _STD_LOC_MEMO.pop(row.get("id"), None)
        return {"generated_description": ""}
    mapped_department, dept_method, dept_source, dept_score = classify_job_department(row)
    enrichment.department_meta = {
        "dept_method": dept_method,
        "dept_source": dept_source,
        "dept_score": dept_score,
    }
    min_e = _to_int_or_none(row.get("min_exp"))
    max_e = _to_int_or_none(row.get("max_exp"))
    memo = _STD_LOC_MEMO.pop(row.get("id"), None)
    if memo is not None and memo[0] == row.get("location"):
        std_loc = memo[1]
    else:
        std_loc = standardize_location(
            row.get("location"), llm_complete=enrichment.complete, cache=LOCATION_CACHE
        )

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
        "experience_range": calculate_experience_string(min_e, max_e),
        "location": std_loc,
        "job_type": normalize_job_type(row.get("job_type"), default="Full Time"),
        "logo_file": _clean_val(comp_data["logo_file_name"]),
        "internal_slug": generate_slug(row.get("title"), company_name),
        "generated_description": generated_description,
        "company_description": _clean_val(comp_data["description"]),
        "department": mapped_department,
        "industry": _clean_val(row.get("industry")),
        "is_synced": False,
    }


def run_pipeline():
    _STD_LOC_MEMO.clear()
    return publish(
        supabase,
        SOURCE_TABLE,
        "*, scrapes(ats_website(companies(name, homepage_url, logo_file_name, description)))",
        enrichment,
        build_row,
        extract_meta=extract_dedup_meta,
        standardize_meta=standardize_dedup_meta,
    )


if __name__ == "__main__":
    run_pipeline()
