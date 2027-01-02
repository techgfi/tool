"""Read public employer job feeds. Keep source dates, tenant links and full role text."""

from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
import random
import re
import time
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

import requests
from bs4 import BeautifulSoup

from location_utils import offline_india_check
from scraper_utils import (
    clean_text, extract_jsonld_jobposting, html_to_text, is_sustainability_title,
    normalize_job_type, parse_posted_date, retry_after_delay,
)


def _retry_after_seconds(response):
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        raw = headers.get("retry-after")
    if raw is None:
        return None
    text = str(raw).strip()
    try:
        parsed = float(text)
        return max(0.0, parsed) if parsed == parsed else None
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


class BoardReader:
    """Bound each employer independently. Failed details are visible and retried next run."""

    def __init__(self, session, delay=0.4, max_details=80, *, page_delay=0.0,
                 rate_limit_retries=2, max_retry_wait=30.0):
        self.session = session
        self.delay = delay
        self.page_delay = page_delay
        self.max_details = max_details
        self.rate_limit_retries = rate_limit_retries
        self.max_retry_wait = max_retry_wait
        self.details = self.failed = self.deferred = 0
        self.last_retry_after = None
        self._pages = 0

    def __call__(self, url, *, detail=False, html=False, payload=None):
        if detail:
            if self.details >= self.max_details:
                self.deferred += 1
                return "" if html else {}
            self.details += 1
            if self.delay > 0:
                time.sleep(self.delay + random.uniform(0.0, self.delay * 0.25))
        elif payload is not None:
            if self._pages and self.page_delay > 0:
                time.sleep(self.page_delay + random.uniform(0.0, self.page_delay * 0.25))
            self._pages += 1
        method = "GET" if payload is None else "POST"
        current_url = url
        current_payload = payload
        redirected = False
        try:
            for attempt in range(self.rate_limit_retries + 1):
                response = self.session.request(
                    method, current_url, json=current_payload, timeout=(5, 18), allow_redirects=False
                )
                # Some public SAP job links redirect from numeric IDs to a localized path.
                if not redirected and response.status_code in (301, 302, 307, 308) and detail and html:
                    from urllib.parse import urljoin
                    target = urljoin(current_url, response.headers.get("Location", ""))
                    if _same_site(target, urlsplit(current_url).netloc) and "/job/" in urlsplit(target).path:
                        redirected = True
                        method, current_url, current_payload = "GET", target, None
                        response = self.session.request(
                            method, current_url, timeout=(5, 18), allow_redirects=False
                        )
                if response.status_code == 429:
                    wait = _retry_after_seconds(response)
                    self.last_retry_after = wait
                    if attempt < self.rate_limit_retries and (wait is None or wait <= self.max_retry_wait):
                        delay = retry_after_delay(response, attempt, base=2.0, cap=self.max_retry_wait)
                        if wait is not None:
                            delay = min(self.max_retry_wait, max(delay, wait))
                        time.sleep(delay)
                        continue
                if response.status_code != 200:
                    raise requests.HTTPError(f"HTTP {response.status_code}", response=response)
                self.last_retry_after = None
                if html:
                    return response.content.decode("utf-8", errors="replace")
                return response.json()
        except (requests.RequestException, ValueError) as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if not detail or status in (401, 403, 429):
                raise
            self.failed += 1
            if self.failed >= 5 and self.failed * 2 >= self.details:
                raise
            return "" if html else {}


_POOL = re.compile(
    r"\b(?:open application|general application|talent (?:pool|network|community)|"
    r"expression of interest|pitch us a role|submit your (?:resume|cv)|future opportunities)\b", re.I
)


def _date(raw):
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _same_site(url, host):
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc.lower() == host and "\\" not in url


def _slug(parts):
    slug = parts.path.strip("/").split("/")[0]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+(?:%20[a-zA-Z0-9_-]+)*", slug):
        raise ValueError("Invalid ATS tenant")
    return slug


def _ashby(parts, fetch, known, board):
    slug = _slug(parts)
    for r in fetch(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")["jobs"]:
        url = r.get("jobUrl") or ""
        if (r.get("isListed") is not True or not _same_site(url, parts.netloc)
                or not urlsplit(url).path.startswith(f"/{slug}/")):
            continue
        yield dict(title=r.get("title"), job_url=url, published_date=r.get("publishedAt"),
                   location=r.get("location"), job_type=r.get("employmentType"), department=r.get("department"),
                   original_description=r.get("descriptionPlain") or html_to_text(r.get("descriptionHtml")))


def _greenhouse(parts, fetch, known, board):
    slug = _slug(parts)
    data = fetch(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
    for r in data["jobs"]:
        url = r.get("absolute_url") or ""
        if (r.get("language", "en").split("-")[0] != "en"
                or not any(_same_site(url, host) for host in ("boards.greenhouse.io", "job-boards.greenhouse.io"))
                or not urlsplit(url).path.startswith(f"/{slug}/jobs/")):
            continue
        departments = r.get("departments") or [{}]
        yield dict(title=r.get("title"), job_url=url, published_date=r.get("first_published"),
                   deadline=r.get("application_deadline"), location=(r.get("location") or {}).get("name"),
                   department=departments[0].get("name"), original_description=html_to_text(unescape(r.get("content") or "")))


def _parts(*names):
    return ", ".join(dict.fromkeys(clean_text(s) for s in names if clean_text(s)))


def _bamboo(parts, fetch, known, board):
    base = f"https://{parts.netloc}/careers"
    for item in fetch(base + "/list")["result"]:
        key = str(item.get("id", ""))
        url = f"{base}/{key}"
        if not key.isdigit() or url in known:
            continue
        r = (fetch(url + "/detail", detail=True).get("result") or {}).get("jobOpening") or {}
        if r.get("jobOpeningStatus") != "Open":
            continue
        loc = r.get("location") or {}
        location = _parts(loc.get("city"), loc.get("state"), loc.get("addressCountry"))
        yield dict(title=r.get("jobOpeningName"), job_url=url, published_date=r.get("datePosted"),
                   location=location, job_type=r.get("employmentStatusLabel"), department=r.get("departmentLabel"),
                   original_description=html_to_text(r.get("description")))


def _breezy(parts, fetch, known, board):
    for item in fetch(f"https://{parts.netloc}/json"):
        url = item.get("url") or ""
        if not _same_site(url, parts.netloc) or not urlsplit(url).path.startswith("/p/") or url in known:
            continue
        detail = extract_jsonld_jobposting(fetch(url, html=True, detail=True)) or {}
        loc = item.get("location") or {}
        yield dict(title=item.get("name"), job_url=url, published_date=detail.get("datePosted"),
                   deadline=detail.get("validThrough"),
                   location=_parts(loc.get("city"), (loc.get("country") or {}).get("name")) or loc.get("name"),
                   job_type=(item.get("type") or {}).get("name"), department=item.get("department"),
                   original_description=html_to_text(detail.get("description")))


def _job_location(body, location):
    # A country-wide board may provide its head office for every role.
    label = re.search(r"(?im)^[ \t]*(?:job |work )?location(?:[ \t]*:[ \t]*|[ \t]+[-–—][ \t]+)([^\n]{2,76})$", body)
    if not label or "india" not in location.lower():
        return location
    value = re.sub(r" +[-–—] +HO$", "", label[1].strip(" .,"), flags=re.I)
    if re.fullmatch(r"(?:remote(?:,| in)? india|india \(remote\)|remote)", value, re.I):
        return "Remote, India"
    if re.search(r"[!?;@]|https?:|(?:open|across|based|posted|located) ", value, re.I):
        return location
    if re.search(r"\bindia\b", value, re.I):
        return value
    if offline_india_check(value) is False:
        return location
    return _parts(value, "India")


def _pinpoint(parts, fetch, known, board):
    for r in fetch(f"https://{parts.netloc}/postings.json")["data"]:
        url = r.get("url") or ""
        if (not _same_site(url, parts.netloc) or "/postings/" not in urlsplit(url).path or url in known
                or (_date(r.get("deadline_at")) or date.max) < board["today"]):
            continue
        loc = r.get("location") or {}
        location = _parts(loc.get("city"), loc.get("province"), loc.get("name"))
        # Pinpoint sends no post date in the directory. Prioritize the India
        # market before requesting individual pages from large multi-country feeds.
        if offline_india_check(location) is not True and not is_sustainability_title(r.get("title")):
            continue
        detail = extract_jsonld_jobposting(fetch(url, html=True, detail=True)) or {}
        body = "\n\n".join(html_to_text(r.get(key)) for key in (
            "description", "key_responsibilities", "skills_knowledge_expertise", "benefits"
        ))
        yield dict(title=r.get("title"), job_url=url, location=_job_location(body, location),
                   published_date=detail.get("datePosted"), deadline=r.get("deadline_at") or detail.get("validThrough"),
                   job_type=r.get("employment_type"), department=((r.get("job") or {}).get("department") or {}).get("name"),
                   original_description=body)


def _workday(parts, fetch, known, board):
    # Main boards are climate employers. Their India jobs can be program,
    # product or engineering roles with no sustainability keyword in the title.
    host = parts.netloc
    tenant = host.split(".")[0]
    site = parts.path.rstrip("/").split("/")[-1]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", site):
        raise ValueError("Invalid Workday site")
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    now = datetime.combine(board["today"], datetime.min.time(), timezone.utc)
    seen = set()
    offset = 0
    for _ in range(30):
        page = fetch(base + "/jobs", payload={"limit": 20, "offset": offset, "appliedFacets": {}, "searchText": "India"})
        items = page["jobPostings"]
        if not items:
            break
        for r in items:
            path = r.get("externalPath") or ""
            url = f"https://{host}/{site}{path}"
            if not path.startswith("/job/") or ".." in path or url in seen or url in known:
                continue
            seen.add(url)
            loc = r.get("locationsText")
            if offline_india_check(loc) is False and not re.search(r"\d+ locations", loc or "", re.I):
                continue
            info = fetch(base + path, detail=True).get("jobPostingInfo") or {}
            if info.get("canApply") is False or info.get("posted") is False:
                continue
            places = [info.get("location") or loc] + (info.get("additionalLocations") or [])
            locations = _parts(*(place for place in places if isinstance(place, str) and offline_india_check(place) is True))
            raw = info.get("postedOn") or r.get("postedOn") or ""
            # "30+ days" is a lower bound, never evidence of an exact date.
            posted = None if "+" in raw else parse_posted_date(raw, now=now)
            yield dict(title=info.get("title") or r.get("title"), location=locations, job_url=url,
                       published_date=posted or info.get("startDate"), deadline=info.get("endDate"),
                       job_type=info.get("timeType"), original_description=html_to_text(info.get("jobDescription")))
        offset += len(items)
        if offset >= page.get("total", offset) or len(items) < 20:
            break


def _sap_date(raw):
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%a %b %d %H:%M:%S UTC %Y").date().isoformat()
    except ValueError:
        return _date(raw)


def _sap_title(title, body):
    if not re.fullmatch(r"(?:(?:senior|sr\.?|assistant|deputy) )?(?:officer|engineer|manager|executive)", title, re.I):
        return title
    # Broad grade-only headings collide under the normal title/company/city key.
    match = re.search(r"(?im)^(?:position name|job designation)\n([^\n]{3,85})$", body)
    if match and match[1].lower() not in ("designation", "role", "individual", "reporting to", "department"):
        name = match[1]
        return name if title.lower() in name.lower() else f"{title} – {name}"
    for line in body.splitlines()[:3]:
        line = re.sub(r"^job description\s*[-–:]\s*", "", line, flags=re.I)
        if re.match(re.escape(title) + r"\s*[-–(]", line, re.I) and len(line) <= 85:
            return line
    return title


def _sap_opening(url, html, host):
    shell = BeautifulSoup(html, "html.parser").select_one(".jobDisplayShell")
    if not shell or not shell.select_one('a.apply[href*="/apply/"]'):
        return None

    def prop(name):
        tag = shell.select_one(f'[itemprop="{name}"]')
        return (tag.get("content") or tag.get_text(" ", strip=True)) if tag else ""

    title = prop("title")
    posted = _sap_date(prop("datePosted"))
    deadline = _sap_date(prop("validThrough"))
    city = prop("addressLocality") or prop("streetAddress")
    if city.lower() in ("in", "bhurai in"):
        city = ""
    country = prop("addressCountry")
    if not city and country == "IN":
        city = {"RJ": "Rajasthan", "HR": "Haryana", "MH": "Maharashtra", "GJ": "Gujarat",
                "TN": "Tamil Nadu", "KA": "Karnataka", "UP": "Uttar Pradesh",
                "MP": "Madhya Pradesh", "TS": "Telangana", "AP": "Andhra Pradesh"}.get(prop("addressRegion"), "")
    location = _parts(city, "India" if country == "IN" or prop("streetAddress") == "IN" else country)
    desc = shell.select_one('[itemprop="description"]')
    if host in ("careers.vestas.com", "jobs.engie.com"):
        # These templates display the employer's dates in different locales.
        spans = shell.select("span.rtltextaligneligible")
        fields = [clean_text(t.get_text(" ", strip=True)) for t in spans]
        if len(fields) < 4:
            return None
        vestas = host == "careers.vestas.com"
        fmt = "%d/%m/%Y" if vestas else "%m/%d/%y"
        try:
            posted = datetime.strptime(fields[1], fmt).date().isoformat()
        except ValueError:
            return None
        location = fields[2 if vestas else 3]
        if not re.search(r"\b(?:India|IN)\b", location):
            return None
        location = re.sub(r"\bIN$", "India", location)
        desc = max(spans, key=lambda tag: len(tag.get_text(strip=True)))
    if not desc or not title:
        return None
    body = html_to_text(str(desc))
    return dict(title=_sap_title(title, body), job_url=url, location=_job_location(body, location),
                published_date=posted, deadline=deadline, original_description=body)


_SAP_RSS = {
    "careers.ey.com": ("ESG", "CCaSS", "Sustainability", "Climate"),
    "careers.bureauveritas.com": ("ESG", "Sustainability", "Environmental", "Safety"),
    "jobs.grundfos.com": ("Sustainability", "Water", "Energy"),
    "jobs.nordex-online.com": ("Sustainability", "Wind", "QHSE"),
}


def _sap_rss(host, fetch):
    for keyword in _SAP_RSS[host]:
        url = f"https://{host}/services/rss/job/?locale=en_US&keywords=({keyword})%20AND%20locationSearch:(India)"
        xml = fetch(url, html=True, detail=True)
        if not xml:
            continue
        root = ElementTree.fromstring(xml)
        if root.find("channel") is None:
            raise ValueError("Expected an employer RSS channel")
        for item in root.findall("channel/item"):
            link = (item.findtext("link") or "").split("?")[0]
            if not _same_site(link, host) or not re.fullmatch(
                r"/(?:[A-Za-z0-9_-]+/)?job/[^/]+/[0-9]+/", urlsplit(link).path
            ):
                continue
            match = re.fullmatch(r"(.+) \(([^,()]+), (?:[A-Z]{2}, )?IN(?:, [^()]*)?\)",
                                 clean_text(item.findtext("title")))
            if not match:
                continue
            title, city = match.groups()
            # EY uses CCaSS for Climate Change and Sustainability Services.
            if host == "careers.ey.com" and re.search(r"\bCCaSS\b", title):
                title = re.sub(r"CCaSS(?: - CCaSS)?(?: Services)?", "Climate Change and Sustainability Services", title)
            try:
                posted = parsedate_to_datetime(item.findtext("pubDate") or "").date()
            except (TypeError, ValueError, OverflowError):
                continue
            yield dict(title=title, location=_parts(city, "India"), job_url=link,
                       published_date=posted.isoformat(), original_description=html_to_text(item.findtext("description") or ""))


def _successfactors(parts, fetch, known, board):
    if parts.netloc in _SAP_RSS:
        yield from _sap_rss(parts.netloc, fetch)
        return
    xml = fetch(f"https://{parts.netloc}/sitemap.xml", html=True)
    root = ElementTree.fromstring(xml)
    if root.tag.split("}")[-1] != "urlset":
        raise ValueError("Expected a public job sitemap")
    for node in root.findall("{*}url/{*}loc"):
        url = (node.text or "").strip()
        if (not _same_site(url, parts.netloc) or url in known
                or not re.fullmatch(r"/job/[^/]+/[0-9]+/", urlsplit(url).path)):
            continue
        slug = unquote(urlsplit(url).path.split("/")[2]).replace("-", " ")
        if parts.netloc in ("careers.vestas.com", "jobs.engie.com") and not re.search(
            r"\b(?:Chennai|Bangalore|Bengaluru|Hyderabad|Mumbai|Pune|Gurugram|Gurgaon|Delhi|Noida|"
            r"Ahmedabad|Vadodara|Coimbatore|India|Chakan|Jaipur|Tiruchirappalli)\b", slug, re.I
        ):
            continue
        if board.get("sustain") and not is_sustainability_title(slug):
            continue
        job = _sap_opening(url, fetch(url, html=True, detail=True), parts.netloc)
        if job:
            yield job


# Only known ATS hosts may be fetched. Never request a URL supplied by an applicant.
FEEDS = {
    "successfactors": (r"(?:careers\.(?:ey|bureauveritas)|jobs\.(?:grundfos|nordex-online)|careers\.(?:renew|vestas|luminousindia)|jobs\.(?:engie|mahindracareers))\.com", _successfactors),
    "workday": (r"[a-z0-9-]+\.wd[0-9]+\.myworkdayjobs\.com", _workday),
    "pinpointhq": (r"[a-z0-9-]+\.pinpointhq\.com", _pinpoint),
    "breezy hr": (r"[a-z0-9-]+\.breezy\.hr", _breezy),
    "bamboohr": (r"[a-z0-9-]+\.bamboohr\.com", _bamboo),
    "ashby": (r"jobs\.ashbyhq\.com", _ashby),
    "greenhouse": (r"(?:job-)?boards\.greenhouse\.io", _greenhouse),
}


def _supported_specialty(title, body):
    """An audit remediation program or generic data engineering team may be unrelated."""
    if re.search(r"\bremediation\b", title, re.I) and not re.search(
        r"\b(?:environmental|contaminat\w*|groundwater|soil|pollution|hazardous|wastewater)\b", title + " " + body, re.I
    ):
        return False
    if re.search(r"\bESG\b", title, re.I) and re.search(
        r"\b(?:role|job title)\s*:\s*[^\n]{0,55}\b(?:engineer|developer)\b", body, re.I
    ):
        return bool(re.search(r"\b(?:ESG|sustainab\w*|emissions?|carbon|climate|environmental|GHG)\b", body, re.I))
    return True


def read_board(board, fetch, known=(), *, today=None):
    today = today or datetime.now(timezone.utc).date()
    parts = urlsplit(board["url"])
    pattern, reader = FEEDS[board["ats"].lower().replace("success factors", "successfactors")]
    if parts.scheme != "https" or not re.fullmatch(pattern, parts.netloc.lower()):
        raise ValueError("Unrecognized public job board")
    jobs = {}
    for job in reader(parts, fetch, known, dict(board, today=today)):
        url = job["job_url"]
        if not url or url in known or url in jobs:
            continue
        posted = _date(job.get("published_date"))
        deadline = _date(job.pop("deadline", None))
        title = clean_text(job.get("title"))
        location = clean_text(job.get("location"))
        body = clean_text(job.get("original_description"))
        if (not posted or not today - timedelta(days=90) < posted <= today
                or (deadline and deadline < today) or not title or not location or _POOL.search(title)
                or len(body.split()) < 60
                or re.search(r"applications from interested employees for this role|internal (?:candidates|employees|applicants) only", body, re.I)):
            continue
        if board.get("sustain") and (
            not is_sustainability_title(title) or offline_india_check(location) is not True
            or not _supported_specialty(title, body)
        ):
            continue
        jobs[url] = dict(title=title, job_url=url, published_date=posted.isoformat(), location=location,
                         job_type=normalize_job_type(job.get("job_type")),
                         department=clean_text(job.get("department")) or None,
                         original_description=body, is_active=True,
                         application_deadline=deadline.isoformat() if deadline else None)
    return list(jobs.values())
