import sys
import unittest
from unittest.mock import MagicMock, patch

from scraper_utils import is_sustainability_title


class BoardFallbackTests(unittest.TestCase):
    def setUp(self):
        with (
            patch.dict(
                sys.modules,
                {
                    "playwright.sync_api": MagicMock(),
                    "playwright.async_api": MagicMock(),
                },
            ),
            patch("dotenv.load_dotenv"),
        ):
            from Sustainability import oracle_common, smart
            from level4 import smart_git
        self.oracle = oracle_common
        self.smart = smart
        self.regular = smart_git

    def test_oracle_defers_unknown_country_until_detail_and_publishing(self):
        for location in ("Bengaluru, Karnataka", "Mumbai", ""):
            self.assertTrue(
                self.oracle._is_india_req(
                    {"PrimaryLocationCountry": "", "PrimaryLocation": location}
                )
            )
        self.assertFalse(self.oracle._is_india_req({"PrimaryLocationCountry": "US"}))
        self.assertTrue(
            self.oracle._is_india_req(
                {
                    "PrimaryLocationCountry": "US",
                    "secondaryLocations": [{"CountryCode": "IN"}],
                }
            )
        )

    def test_relevant_titles_without_generic_ecosystem_matches(self):
        for title in (
            "Environmental Director",
            "Environmental Advisor",
            "Offshore Wind Lead",
            "Wind Operations Manager",
            "Water Analyst",
            "Water Infrastructure Lead",
            "Ecosystem Restoration",
            "Occupational Health Nurse",
            "Hazardous Materials Manager",
            "Soil Scientist",
        ):
            self.assertTrue(is_sustainability_title(title), title)
        for title in (
            "Developer Ecosystem Lead",
            "Furniture Restoration Technician",
            "Linux Environment Admin",
        ):
            self.assertFalse(is_sustainability_title(title), title)

    def test_api_and_browser_jobs_can_be_inserted_together(self):
        site = "https://careers.smartrecruiters.com/Acme"
        data = {"content": [{"id": "123", "name": "Analyst"}], "totalFound": 1}
        with patch.object(self.regular, "_get_json", return_value=data):
            api, _ = self.regular.fetch_via_api(site, "s1")
        del api[0]["slug"], api[0]["posting_id"]
        page = MagicMock(url=site)
        page.goto.return_value.status = 200
        items = MagicMock()
        items.first.count.return_value = 0
        items.count.return_value = 1
        field = items.nth.return_value.locator.return_value.first
        field.count.return_value = 1
        field.inner_text.return_value = "Consultant"
        field.get_attribute.return_value = "https://jobs.smartrecruiters.com/Acme/456"
        page.locator.return_value = items
        browser, status = self.regular._scrape_site_playwright(page, site, "s2")
        self.assertEqual(status, "success")
        self.assertEqual(api[0].keys(), browser[0].keys())
        db = MagicMock()
        self.regular._insert_jobs(db, api + browser)
        db.table.return_value.insert.assert_called_once_with(api + browser)

    def test_detail_fallback_preserves_listing_metadata(self):
        self.check_detail_location({"city": "Mumbai"}, "", "Mumbai")

    def test_browser_country_beats_bare_remote_listing(self):
        from location_utils import is_india_location

        location = self.check_detail_location(
            {"remote": True}, "Boston, US", "Remote, Boston, US"
        )
        self.assertFalse(is_india_location(location))

    def check_detail_location(self, listing_location, browser_location, expected):
        mod = self.smart
        company = {
            "id": 1,
            "jobs_page_url": "https://careers.smartrecruiters.com/Acme",
            "ats_detected": "SmartRecruiters",
        }
        listing = {
            "id": "123",
            "name": "Wind Analyst",
            "location": listing_location,
            "releasedDate": "2026-12-01",
            "department": {"label": "Energy"},
        }
        pw = MagicMock()
        browser = pw.return_value.__enter__.return_value.chromium.launch.return_value
        page = browser.new_context.return_value.new_page.return_value
        page.goto.return_value.status = 200
        page.content.return_value = '<script type="application/ld+json">{"@type":"JobPosting","description":"Recovered role"}</script>'

        def locator(selector):
            element = MagicMock()
            element.first.count.return_value = int(
                bool(browser_location) and selector == ".c-spl-job-location__place"
            )
            element.first.inner_text.return_value = browser_location
            return element

        page.locator.side_effect = locator
        with (
            patch.object(mod, "create_supabase_from_env"),
            patch.object(mod, "fetch_all_rows", return_value=[company]),
            patch.object(mod, "load_existing_urls", return_value=set()),
            patch.object(mod, "sync_playwright", pw),
            patch.object(
                mod,
                "_get_json",
                side_effect=[{"content": [listing], "totalFound": 1}, {"jobAd": {}}],
            ),
            patch.object(mod, "upsert_jobs_batched", return_value=(1, 0)) as write,
        ):
            mod.run()
        row = write.call_args.args[2][0]
        self.assertEqual(row["original_description"], "Recovered role")
        self.assertEqual(row["location"], expected)
        self.assertEqual(row["department"], "Energy")
        self.assertEqual(row["published_date"], "2026-12-01")
        page.goto.assert_called_once()
        browser.close.assert_called_once()
        return row["location"]

    def test_smart_foreign_listing_cannot_become_indian(self):
        from location_utils import is_india_location, standardize_location
        from scraper_utils import smart_location

        target = {
            "url": "https://careers.smartrecruiters.com/Acme",
            "company_sustain_id": 1,
        }
        for city, region, code in (
            ("Hyderabad", "Sindh", "pk"),
            ("Lahore", "Punjab", "pk"),
            ("Kochi", "", "jp"),
            ("", "", "us"),
        ):
            loc = {"city": city, "region": region, "country": code}
            payload = {
                "content": [{"id": "1", "name": "Wind Analyst", "location": loc}],
                "totalFound": 1,
            }
            with patch.object(self.smart, "_get_json", return_value=payload):
                self.assertEqual(
                    self.smart._discover_api(target, set(), set(), set()), []
                )
            raw = smart_location({"remote": True}, smart_location(loc))
            self.assertFalse(is_india_location(raw))
            self.assertNotIn("India", standardize_location(raw))
        self.assertEqual(
            smart_location({"remote": True}, "Mumbai, India"), "Remote, Mumbai, India"
        )

    def test_foreign_detail_blocks_browser_fallback(self):
        with patch.object(
            self.smart, "_get_json", return_value={"location": {"country": "us"}}
        ):
            with self.assertRaises(self.smart.ForeignPosting):
                self.smart._fetch_detail_api({"slug": "acme", "posting_id": "1"})

    def test_structured_country_overrides_indian_homonyms(self):
        import pycountry
        from location_utils import is_india_location, standardize_location
        from scraper_utils import smart_location

        for country in pycountry.countries:
            if country.alpha_2 == "IN":
                continue
            raw = smart_location({"city": "Mumbai", "country": country.alpha_2.lower()})
            self.assertFalse(is_india_location(raw), raw)
            self.assertFalse(
                standardize_location(raw).endswith(", Maharashtra, India"), raw
            )
        for city, code in (
            ("Salem", "de"),
            ("Hyderabad", "gb"),
            ("Agra", "it"),
            ("Agra", "br"),
            ("Bangalore", "fr"),
            ("Delhi", "ca"),
        ):
            raw = smart_location({"remote": True, "city": city, "country": code})
            self.assertFalse(is_india_location(raw), raw)
            self.assertNotIn(
                ", India",
                standardize_location(raw, llm_complete=lambda _: "Delhi, India"),
            )
        self.assertTrue(
            is_india_location(smart_location({"city": "Salem", "country": "in"}))
        )

    def test_partial_location_preserves_remote_once(self):
        from scraper_utils import smart_browser_location, smart_location

        self.assertEqual(
            smart_browser_location("Boston", "Remote, Boston, US"), "Remote, Boston, US"
        )
        self.assertEqual(
            smart_location(
                {"city": "Mumbai", "country": "in"}, "Remote, Mumbai, India"
            ),
            "Remote, Mumbai, India",
        )
        self.assertEqual(smart_location({"city": "Remote"}, "Remote"), "Remote")
