"""Zoho job pages shared by both pipelines."""

from bs4 import BeautifulSoup

from scraper_utils import clean_text


def parse_detail(soup: BeautifulSoup) -> dict:
    data = {
        "title": "",
        "posted": "",
        "experience": "",
        "job_type": "",
        "location_parts": [],
        "description": "",
        "department": "",
        "industry": "",
    }
    for sel in (
        "div.tem3-titleBlock h1",
        "div.tem4-col2_hdr h2",
        "div.cw-jobheader-information h1",
    ):
        el = soup.select_one(sel)
        if el:
            txt = clean_text(el.get_text(" ", strip=True).split("\n")[0])
            if txt:
                data["title"] = txt
                break

    for sel in (
        "div.job-dec-block_new",
        "div.cw-jobdescription",
        "div.temp4-content",
        "span#spandesc",
        "div.tem3ContentBlock",
    ):
        el = soup.select_one(sel)
        if el:
            txt = clean_text(el.get_text("\n", strip=True))
            if txt:
                data["description"] = txt
                break

    def apply_kv(label: str, value: str):
        if not label or not value:
            return
        lbl = label.lower().strip()
        val = clean_text(value)
        if not val:
            return
        if any(
            x in lbl
            for x in (
                "closing",
                "expiry",
                "expire",
                "target date",
                "deadline",
                "valid through",
                "last date",
                "end date",
                "application end",
            )
        ):
            if not data.get("expiry_date"):
                data["expiry_date"] = val
            return
        if (
            any(
                x in lbl
                for x in ("date opened", "posted on", "date posted", "published", "posting date", "open date")
            )
            and not data["posted"]
        ):
            data["posted"] = val
        elif "job type" in lbl and not data["job_type"]:
            data["job_type"] = val
        elif "experience" in lbl and not data["experience"]:
            data["experience"] = val
        elif any(x in lbl for x in ("department", "function", "business unit", "division", "team")) and not data["department"]:
            data["department"] = val
        elif "industry" in lbl and not data["industry"]:
            data["industry"] = val
        elif any(
            x in lbl
            for x in ("location", "city", "state", "province", "country", "region")
        ) and val.lower() not in {p.lower() for p in data["location_parts"]}:
            data["location_parts"].append(val)

    crawlable = soup.select_one("div.cw-crawlable-job")
    if crawlable:
        title = crawlable.find("h1", recursive=False)
        if title and not data["title"]:
            data["title"] = clean_text(title.get_text(" ", strip=True))
        # Only read the job body. The summary can include recruiter contact data.
        heading = crawlable.find("h2", recursive=False)
        if (
            heading
            and not data["description"]
            and heading.get_text(strip=True).casefold() == "job description"
        ):
            parts = []
            for item in heading.find_next_siblings():
                if item.name == "h2":
                    break
                if item.name in ("p", "ul", "ol", "div", "section"):
                    text = item.get_text("\n", strip=True) if item.name in ("ul", "ol") else item.get_text(" ", strip=True)
                    if text:
                        parts.append(text)
            data["description"] = clean_text("\n".join(parts))
        for li in crawlable.select(":scope > ul > li"):
            label, _, value = li.get_text(" ", strip=True).partition(":")
            apply_kv(label, value)

    for li in soup.select("ul.cw-summary-list li"):
        spans = li.find_all("span")
        if len(spans) >= 2:
            apply_kv(spans[0].get_text(strip=True), spans[1].get_text(strip=True))
    for block in soup.select("div.tem3ContentBlock div.tem3-TextCont"):
        lbl = block.find("span")
        val = block.select_one("div.tem3-RightSideText")
        if lbl and val:
            apply_kv(lbl.get_text(" ", strip=True), val.get_text(" ", strip=True))

    data["raw_location"] = ", ".join(data["location_parts"])
    return data
