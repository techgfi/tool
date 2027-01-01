"""Regression cases taken from real gaps in the publication and alert feeds."""

import importlib
import sys
import unittest
from unittest.mock import patch


class DepartmentTests(unittest.TestCase):
    def test_specific_role_beats_generic_or_contradictory_ats_label(self):
        with patch.dict(sys.modules), patch("dotenv.load_dotenv"), patch("supabase.create_client"):
            regular = importlib.import_module("level5.level5")
            sustain = importlib.import_module("Sustainability.level5_sustain")
        cases = (
            ("Data Science Associate - AI/ML", "Engineering", "Data Science & AI/ML"),
            ("Head – Mechanical Engineeering", "Software Engineering", "Engineering & Technical Solutions"),
            ("Deputy General Manager- Design (Roads & Highways)", "Management", "Green Building & Engineering"),
            ("Video Editor", "Marketing", "Design & Creative"),
            ("Lead Battery Management Systems Engineer", "Engineering", "Energy Storage & Battery Systems"),
            ("EV Charging Infrastructure Specialist", "Operations", "Electric Vehicles & Charging Infrastructure"),
            ("Senior Program Manager - Climate", "Management", "Project & Program Management"),
            ("Sustainable Finance Analyst", "Finance", "Climate Finance & Impact Investing"),
            ("ESG Reporting Manager", "Operations", "Environmental, ESG & Sustainability"),
        )
        for mod in (regular, sustain):
            for title, dept, category in cases:
                with self.subTest(module=mod.__name__, title=title):
                    self.assertEqual(mod.classify_job_department({"title": title, "department": dept})[0], category)


class LeverRecoveryTests(unittest.TestCase):
    def test_live_lever_repairs_only_confirmed_missing_dates_and_shorter_descriptions(self):
        import json
        import httpx
        from postgrest import SyncPostgrestClient
        from level4.lever_git import run_discovery

        base = "https://jobs.lever.co/greenteam/"
        postings = [
            {"text": "ESG Analyst", "hostedUrl": base + "1", "createdAt": 1798761600000,
             "descriptionPlain": "Company\nbackground", "lists": [
                 {"text": "Role", "content": "<li>Measure business emissions and develop mitigation plans.</li>"}]},
            {"text": "Climate Analyst", "hostedUrl": base + "4", "createdAt": 1798761600000,
             "descriptionPlain": "About our\ncompany", "lists": [{"content": "<li>Develop carbon inventories.</li>"}]},
            {"text": "Program Manager", "hostedUrl": base + "2", "descriptionPlain": "Intro"},
            {"text": "Project Manager", "hostedUrl": base + "3", "createdAt": 1798761600000,
             "descriptionPlain": "Short"},
        ]
        writes = []

        def handle(request):
            table = request.url.path.split("/")[-1]
            if table == "ats_website":
                return httpx.Response(200, json=[{"id": "board", "ats_url": base, "ats_name": "Lever"}])
            if table == "scrapes":
                return httpx.Response(201, json=[])
            params = request.url.params
            if request.method == "PATCH":
                self.assertEqual(params["is_active"].lower(), "eq.true")
                if params["id"] == "eq.4":
                    self.assertEqual(params["published_date"], "eq.2027-01-01")
                else:
                    self.assertEqual(params["published_date"], "is.null")
                writes.append((params["id"], params["job_url"], json.loads(request.content)))
                return httpx.Response(200, json=[{}])
            self.assertEqual(request.method, "GET")
            return httpx.Response(200, json=[
                {"id": i, "job_url": base + str(i), "original_description":
                 "Company background" if i == 1 else "Existing description is much more informative"}
                for i in (1, 2, 3)
            ] + [{"id": 4, "job_url": base + "4", "published_date": "2027-01-01",
                  "original_description": "About our company"}])
        db = SyncPostgrestClient("https://example.invalid", http_client=httpx.Client(transport=httpx.MockTransport(handle)))
        with patch("requests.Session.get", return_value=httpx.Response(200, json=postings)):
            self.assertEqual(run_discovery(db), 0)
        self.assertEqual(len(writes), 3)
        self.assertNotIn("published_date", writes[-1][2])
        self.assertIn("Develop carbon inventories", writes[-1][2]["original_description"])
        self.assertEqual(writes[0][:2], ("eq.1", "eq." + base + "1"))
        self.assertIn("Measure business emissions", writes[0][2]["original_description"])
        self.assertEqual(writes[1], ("eq.3", "eq." + base + "3", {"published_date": "2027-01-01"}))
