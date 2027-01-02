"""Real employer payload shapes reduced to public opening fields."""

from datetime import date, timedelta
import unittest

from level4.public_feeds import read_board

TODAY = date(2027, 1, 1)
BODY = "Measure and report emissions from power projects across India. " * 9


def board(ats, url, *, sustain=False):
    return {"ats": ats, "url": url, "sustain": sustain, "company": "Energy"}


class Site:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.pages[url]


class FeedTests(unittest.TestCase):
    def test_ashby_accepts_only_current_listed_jobs_with_real_location_and_employer_url(self):
        base = "https://jobs.ashbyhq.com/storage"
        role = dict(title="Battery Systems Engineer", jobUrl=base + "/job1", isListed=True,
                    publishedAt="2026-12-31T05:32:01Z", employmentType="FullTime",
                    location="Bengaluru", department="Engineering", descriptionPlain=BODY)
        skipped = [dict(isListed=False), dict(jobUrl="https://other.example/apply"),
                   dict(publishedAt=None), dict(publishedAt="2027-01-02"), dict(location=""),
                   dict(title="General Application"), dict(descriptionPlain="Sign in to apply"),
                   dict(publishedAt=str(TODAY - timedelta(days=92)))]
        records = [dict(role, **{"jobUrl": base + f"/{i}", **delta}) for i, delta in enumerate(skipped)]
        site = Site({"https://api.ashbyhq.com/posting-api/job-board/storage": {"jobs": records + [role, role]}})
        jobs = read_board(board("Ashby", base), site, today=TODAY)
        self.assertEqual([x["job_url"] for x in jobs], [base + "/job1"])
        self.assertEqual(jobs[0]["published_date"], "2026-12-31")
        self.assertEqual(jobs[0]["job_type"], "Full Time")
        self.assertEqual(jobs[0]["location"], "Bengaluru")

    def test_ashby_encoded_spaces_do_not_allow_encoded_paths(self):
        site = Site({"https://api.ashbyhq.com/posting-api/job-board/Pulsora%20Inc": {"jobs": []}})
        base = "https://jobs.ashbyhq.com/Pulsora"
        self.assertEqual(read_board(board("Ashby", base + "%20Inc"), site), [])
        with self.assertRaises(ValueError):
            read_board(board("Ashby", base + "%2FInc"), site)

    def test_greenhouse_respects_first_publication_deadline_and_sustainability_scope(self):
        r = dict(title="ESG Analyst", absolute_url="https://job-boards.greenhouse.io/grid/jobs/1",
                 location={"name": "Bengaluru, India"}, first_published="2026-12-21T00:00:00Z",
                 updated_at="2027-01-01T00:00:00Z", content="&lt;p&gt;" + BODY + "&lt;/p&gt;")
        jobs = [dict(r, **{"absolute_url": r["absolute_url"] + str(i), **d}) for i, d in enumerate([
            {"application_deadline": "2026-12-31"}, {"location": {"name": "Paris, France"}},
            {"first_published": "2025-01-01"}, {"title": "Collections Manager - PV"},
            {"title": "Unrelated sales manager"}, {"language": "fr"}])]
        site = Site({"https://boards-api.greenhouse.io/v1/boards/grid/jobs?content=true": {"jobs": jobs + [r]}})
        result = read_board(board("Greenhouse", "https://boards.greenhouse.io/grid", sustain=True),
                            site, today=TODAY)
        self.assertEqual([(j["published_date"], j["original_description"]) for j in result],
                         [("2026-12-21", BODY.strip())])

    def test_bamboo_only_reads_unseen_job_pages_and_rejects_a_closed_opening(self):
        base = "https://solar.bamboohr.com/careers"
        detail = dict(jobOpeningName="Solar Engineer", jobOpeningStatus="Open", datePosted="2026-12-22",
                      location={"city": "Chennai", "addressCountry": "India"}, description=BODY)
        site = Site({base + "/list": {"result": [{"id": "12"}, {"id": "13"}, {"id": "14"}]},
                     base + "/13/detail": {"result": {"jobOpening": detail}},
                     base + "/14/detail": {"result": {"jobOpening": dict(detail, jobOpeningStatus="Closed")}}})
        result = read_board(board("BambooHR", base), site, {base + "/12"}, today=TODAY)
        self.assertEqual([(j["job_url"], j["location"]) for j in result], [(base + "/13", "Chennai, India")])

    def test_breezy_uses_original_detail_date_instead_of_a_refreshed_feed_timestamp(self):
        import json
        base = "https://impact.breezy.hr"
        row = dict(name="Climate Associate", url=base + "/p/job1", location={"name": "Delhi, IN"},
                   published_date="2027-01-01T01:00:00Z")
        posting = {"@type": "JobPosting", "datePosted": "2026-12-22", "description": BODY}
        site = Site({base + "/json": [row, dict(row, url="https://elsewhere.example/p/1")],
                     row["url"]: '<script type="application/ld+json">' + json.dumps(posting) + '</script>'})
        jobs = read_board(board("Breezy HR", base), site, today=TODAY)
        self.assertEqual([job["published_date"] for job in jobs], ["2026-12-22"])

    def test_pinpoint_keeps_application_location_and_rejects_expired_postings(self):
        import json
        base = "https://sun.pinpointhq.com"
        url = base + "/en/postings/123"
        posting = {"@type": "JobPosting", "datePosted": "2026-12-27", "description": BODY}
        item = dict(url=url, title="Product Analyst", description=BODY, location={"name": "Mumbai, India"},
                    skills_knowledge_expertise="<p>Data analysis using Python.</p>")
        site = Site({base + "/postings.json": {"data": [item, dict(item, url=url+"b",deadline_at="2026-12-28")]},
                     url: '<script type="application/ld+json">' + json.dumps(posting) + '</script>'})
        jobs = read_board(board("Pinpointhq", base), site, today=TODAY)
        self.assertEqual([j["title"] for j in jobs], ["Product Analyst"])
        self.assertIn("Python", jobs[0]["original_description"])

    def test_workday_fetches_india_program_roles_on_clean_employer_boards_and_honors_can_apply(self):
        root = "https://wri.wd501.myworkdayjobs.com"
        api = root + "/wday/cxs/wri/WRI_India"
        entry = dict(title="Program Manager", locationsText="New Delhi, India",
                     postedOn="Posted 30+ Days Ago", externalPath="/job/Delhi/Manager_1")
        detail = dict(title="Program Manager", location="New Delhi, India", jobDescription=BODY,
                      canApply=True, posted=True, startDate="2026-11-15", postedOn="Posted 30+ Days Ago")
        site = Site({api+"/jobs": {"total": 3, "jobPostings": [entry, dict(entry, externalPath="/job/Delhi/Closed_2"),
                                                              dict(entry, externalPath="/job/Delhi/Old_3")]},
                     api+entry["externalPath"]: {"jobPostingInfo": detail},
                     api+"/job/Delhi/Closed_2": {"jobPostingInfo": dict(detail, canApply=False)},
                     api+"/job/Delhi/Old_3": {"jobPostingInfo": dict(detail, endDate="2026-12-31")}})
        jobs = read_board(board("Workday", root+"/en-US/WRI_India"), site, today=TODAY)
        self.assertEqual([j["job_url"] for j in jobs], [root+"/WRI_India/job/Delhi/Manager_1"])
        self.assertEqual(jobs[0]["published_date"], "2026-11-15")
        self.assertEqual(site.calls[0][1]["payload"]["searchText"], "India")

    def test_renew_uses_employer_date_not_sitemap_crawl_time_and_keeps_deadline(self):
        base = "https://careers.renew.com"
        link = base + "/job/Gurgaon-Project-Finance/123/"
        xml = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
               f'<url><loc>{link}</loc><lastmod>2027-01-01</lastmod></url>'
               '<url><loc>https://other.example/job/test/2/</loc></url></urlset>')
        html = f"""<div class="jobDisplayShell">
          <meta itemprop="datePosted" content="Wed Dec 30 02:00:00 UTC 2026">
          <meta itemprop="validThrough" content="Thu Jan 14 18:30:00 UTC 2027">
          <meta itemprop="addressLocality" content="Gurgaon">
          <meta itemprop="addressCountry" content="IN">
          <h1 itemprop="title">Project Finance Manager</h1>
          <a class="apply" href="/talentcommunity/apply/123/">Apply now</a>
          <span itemprop="description">{BODY}</span></div>"""
        site = Site({base + "/sitemap.xml": xml, link: html})
        target = board("SuccessFactors", base + "/search/")
        result = read_board(target, site, today=TODAY)
        self.assertEqual([j["location"] for j in result], ["Gurgaon, India"])
        self.assertEqual(result[0]["published_date"], "2026-12-30")
        self.assertEqual(result[0]["application_deadline"], "2027-01-14")
        self.assertEqual(read_board(target, site, today=date(2027, 1, 15)), [])
        site.pages[link] = html.replace('class="apply"', 'class="closed"')
        self.assertEqual(read_board(target, site, today=TODAY), [])

    def test_adapter_stops_on_rate_limit_and_never_follows_external_detail_redirect(self):
        from unittest.mock import Mock
        from level4.public_feeds import BoardReader
        import requests
        client = Mock()
        first = Mock(status_code=302, headers={"Location": "https://other.example/redirect"})
        second = Mock(status_code=429, headers={"Retry-After": "180"})
        client.request.side_effect = [first, second]
        api = BoardReader(client, delay=0)
        self.assertFalse(api("https://a.example/1", detail=True))
        with self.assertRaises(requests.HTTPError):
            api("https://a.example/2", detail=True)
        self.assertFalse(client.request.call_args.kwargs["allow_redirects"])
        self.assertEqual(client.request.call_count, 2)

    def test_explicit_job_site_overrides_default_office_and_preserves_remote_country(self):
        import json
        base = "https://sun.pinpointhq.com"
        site = Site({base + "/postings.json": {"data": []}})
        for i, loc in enumerate(("Balangir, Odisha", "Remote in India")):
            url = base + f"/en/postings/{i}"
            site.pages[base+"/postings.json"]["data"].append(dict(
                url=url, title="Data Engineer", location={"city": "New Delhi", "name": "India"},
                description=f"<p>Job Location: {loc}</p><p>{BODY}</p>"))
            site.pages[url] = '<script type="application/ld+json">' + json.dumps(
                {"@type":"JobPosting", "datePosted":"2026-12-28"}) + '</script>'
        jobs = read_board(board("Pinpointhq",base), site, today=TODAY)
        self.assertEqual([j["location"] for j in jobs], ["Balangir, Odisha, India", "Remote, India"])

    def test_sap_extracts_specific_position_from_employer_template_and_skips_internal_requisitions(self):
        root = "https://careers.luminousindia.com"
        url = root + "/job/Gopalpur-Engineer/123/"
        html = f"""<div class="jobDisplayShell"><a class="apply" href="/apply/123/">Apply</a>
        <meta itemprop="addressLocality" content="Gopalpur"><meta itemprop="addressCountry" content="IN">
        <meta itemprop="datePosted" content="Wed Dec 30 02:00:00 UTC 2026">
        <h1 itemprop="title">Engineer</h1>
        <span itemprop="description"><p>Position Name</p><p>Process &amp; Quality</p><p>Designation</p>
        <p>Engineer</p><p>{BODY}</p></span></div>"""
        site = Site({root+"/sitemap.xml": f"<urlset><url><loc>{url}</loc></url></urlset>", url: html})
        target = board("SuccessFactors",root)
        jobs = read_board(target, site, today=TODAY)
        self.assertEqual(jobs[0]["title"], "Engineer – Process & Quality")
        site.pages[url] = html.replace(BODY, "We seek applications from interested employees for this role. " + BODY)
        self.assertEqual(read_board(target, site, today=TODAY), [])


def test_ey_rss_matches_actual_specialties_and_drops_tracking_and_false_positives():
    host = "https://careers.ey.com"
    def feed(url, **kwargs):
        assert url.startswith(host + "/services/rss/job/")
        return "<rss><channel>" + "".join(
            f"""<item><title>{title} (Mumbai, MH, IN, 400028)</title>
            <pubDate>Wed, 30 Dec 2026 2:01:00 GMT</pubDate>
            <description>{BODY}</description><link>{domain}/ey/job/opening/{index}/?utm_source=rss</link></item>"""
            for index, (title, domain) in enumerate([
                ("Consultant - CCaSS", host), ("Consultant - Tax", host),
                ("ESG Analyst", "https://other.example")])) + "</channel></rss>"
    jobs = read_board(board("SuccessFactors", host + "/ey/search/", sustain=True), feed, today=TODAY)
    assert len(jobs) == 1
    assert jobs[0]["job_url"] == host + "/ey/job/opening/0/"
    assert jobs[0]["location"] == "Mumbai, India"
    assert jobs[0]["published_date"] == "2026-12-30"


def test_job_location_reads_dashes_but_not_prose():
    from level4.public_feeds import _job_location
    assert _job_location("Location - Gurugram, Haryana\nEducation - Degree", "India") == "Gurugram, Haryana, India"
    assert _job_location("Location – Gurgaon - HO", "India") == "Gurgaon, India"
    assert _job_location("Location-independent role", "India") == "India"


def test_sap_preserves_state_even_with_placeholder_city():
    from level4.public_feeds import _sap_opening
    html = """<div class="jobDisplayShell"><a class="apply" href="/apply/12"></a>
    <meta itemprop="addressLocality" content="Bhurai In"><meta itemprop="addressCountry" content="IN">
    <meta itemprop="addressRegion" content="RJ"><h1 itemprop="title">Associate (HSE)</h1>
    <div itemprop="description">Ensure site safety.</div></div>"""
    assert _sap_opening("https://careers.renew.com/job/x/12/", html, "careers.renew.com")["location"] == "Rajasthan, India"


def test_sustainability_requires_evidence_for_ambiguous_remediation_or_conflicting_role():
    base = "https://jobs.ashbyhq.com/research"
    jobs = [
        ("Remediation Reporting Analyst", "Manage audit trails and risk controls. " * 15),
        ("Environmental Remediation Engineer", "Manage contaminated site cleanup. " * 18),
        ("ESG POD Lead", "Role: Azure Lead Data Engineer\n" + "Build data lakes and pipelines. " * 18),
        ("ESG POD Lead", "Role: Lead Data Engineer\n" + "Build emissions reporting pipelines. " * 18),
    ]
    records = [dict(title=t, jobUrl=base + "/" + str(i), isListed=True,
                    publishedAt="2026-12-29", location="Mumbai, India", descriptionPlain=body)
               for i, (t, body) in enumerate(jobs)]
    site = Site({"https://api.ashbyhq.com/posting-api/job-board/research": {"jobs": records}})
    selected = read_board(board("Ashby", base, sustain=True), site, today=TODAY)
    assert [j["job_url"] for j in selected] == [base + "/1", base + "/3"]


def test_board_reader_retries_429_with_retry_after_and_caps_long_wait():
    from email.utils import format_datetime
    from unittest.mock import Mock, patch
    import requests
    from datetime import datetime, timedelta, timezone
    from level4.public_feeds import BoardReader

    # 1. Numeric Retry-After within cap retries and succeeds.
    client = Mock()
    client.request.side_effect = [
        Mock(status_code=429, headers={"Retry-After": "4"}),
        Mock(status_code=200, headers={}, json=lambda: {"ok": True}),
    ]
    api = BoardReader(client, delay=0, rate_limit_retries=2, max_retry_wait=20.0)
    with patch("level4.public_feeds.time.sleep") as sleep, patch("scraper_utils.random.uniform", return_value=0.25):
        assert api("https://a.example/jobs") == {"ok": True}
    assert client.request.call_count == 2
    sleep.assert_called_once_with(4.25)
    assert api.last_retry_after is None

    # 2. HTTP-date Retry-After within cap is honored.
    target_dt = datetime.now(timezone.utc) + timedelta(seconds=6)
    http_date = format_datetime(target_dt, usegmt=True)
    client.request.reset_mock()
    client.request.side_effect = [
        Mock(status_code=429, headers={"retry-after": http_date}),
        Mock(status_code=200, headers={}, json=lambda: {"ok": True}),
    ]
    with patch("level4.public_feeds.time.sleep") as sleep, patch("scraper_utils.random.uniform", return_value=0.2):
        assert api("https://a.example/jobs") == {"ok": True}
    assert 4.0 <= sleep.call_args.args[0] <= 20.0

    # 3. Retry-After above max_retry_wait fails fast without sleeping and records wait hint.
    client.request.reset_mock()
    client.request.side_effect = [Mock(status_code=429, headers={"Retry-After": "75"})]
    with patch("level4.public_feeds.time.sleep") as sleep:
        try:
            api("https://a.example/jobs")
        except requests.HTTPError:
            pass
        else:
            raise AssertionError("Expected HTTPError on long Retry-After")
    assert client.request.call_count == 1
    sleep.assert_not_called()
    assert api.last_retry_after == 75.0

    # 4. Exhausted retries raise HTTPError; non-429 status (500) is not retried.
    client.request.reset_mock()
    client.request.side_effect = [Mock(status_code=429, headers={})] * 3
    with patch("level4.public_feeds.time.sleep") as sleep, patch("scraper_utils.random.uniform", return_value=0.1):
        try:
            api("https://a.example/jobs")
        except requests.HTTPError:
            pass
        else:
            raise AssertionError("Expected HTTPError after exhausting 429 retries")
    assert client.request.call_count == 3
    assert [c.args[0] for c in sleep.call_args_list] == [2.1, 4.1]

    client.request.reset_mock()
    client.request.side_effect = [Mock(status_code=500, headers={})]
    with patch("level4.public_feeds.time.sleep") as sleep:
        try:
            api("https://a.example/jobs")
        except requests.HTTPError:
            pass
        else:
            raise AssertionError("Expected HTTPError on 500")
    assert client.request.call_count == 1
    sleep.assert_not_called()


def test_board_reader_pages_and_same_site_redirect_429():
    from unittest.mock import Mock, patch
    from level4.public_feeds import BoardReader

    client = Mock()
    client.request.side_effect = [
        Mock(status_code=200, headers={}, json=lambda: {"page": 1}),
        Mock(status_code=200, headers={}, json=lambda: {"page": 2}),
    ]
    api = BoardReader(client, delay=0, page_delay=0.5)
    with patch("level4.public_feeds.time.sleep") as sleep, patch("level4.public_feeds.random.uniform", return_value=0.1):
        assert api("https://w.wd1.myworkdayjobs.com/wday/cxs/w/s/jobs", payload={"offset": 0}) == {"page": 1}
        assert api("https://w.wd1.myworkdayjobs.com/wday/cxs/w/s/jobs", payload={"offset": 20}) == {"page": 2}
    sleep.assert_called_once_with(0.6)

    client.request.reset_mock()
    client.request.side_effect = [
        Mock(status_code=302, headers={"Location": "/job/Delhi/123/"}),
        Mock(status_code=429, headers={"Retry-After": "2"}),
        Mock(status_code=200, headers={}, content=b"<html>ok</html>"),
    ]
    api = BoardReader(client, delay=0)
    with patch("level4.public_feeds.time.sleep") as sleep, patch("scraper_utils.random.uniform", return_value=0.1):
        assert api("https://careers.renew.com/123", detail=True, html=True) == "<html>ok</html>"
    assert client.request.call_args_list[2].args == ("GET", "https://careers.renew.com/job/Delhi/123/")
    assert client.request.call_args_list[2].kwargs["allow_redirects"] is False
    sleep.assert_called_once_with(2.1)
