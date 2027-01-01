import json
import unittest
from unittest.mock import patch

import httpx
from postgrest import SyncPostgrestClient

from maintenance import pages, run

ZOHO_URL = "https://example.zohorecruit.in/jobs/Careers/1234567890123/Role"


class MaintenanceTests(unittest.TestCase):
    def test_pages_composite_tie_breaker_does_not_skip_duplicate_keys(self):
        seen_or = []

        def handler(request):
            if "or" in request.url.params:
                seen_or.append(request.url.params["or"])
                if len(seen_or) == 1:
                    return httpx.Response(
                        200,
                        json=[{"publication_id": 10, "action": "suspect"}],
                    )
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {"publication_id": 10, "action": "closed"},
                    {"publication_id": 10, "action": "duplicate"},
                ],
            )

        db = SyncPostgrestClient(
            "https://example.invalid",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        rows = [r for batch in pages(db, "publication_reviews", "publication_id", size=2, tie_breaker="action") for r in batch]
        self.assertEqual(len(rows), 3)
        self.assertEqual(seen_or, ["(publication_id.gt.10,and(publication_id.eq.10,action.gt.duplicate))"])

    @patch("maintenance.time.sleep")
    @patch("maintenance.listing_status")
    def test_apply_updates_suspect_in_place_and_skips_already_closed_or_duplicate(self, mock_status, _sleep):
        dup_url = "https://example.zohorecruit.in/jobs/Careers/9999999999999/Dup"
        mock_status.side_effect = lambda u: "listed" if u == dup_url else "closed"
        methods = []

        def handler(request):
            methods.append((request.method, request.url.path.rsplit("/", 1)[-1], dict(request.url.params)))
            if request.method == "PATCH":
                return httpx.Response(200, json=[json.loads(request.content)])
            if request.method == "POST":
                return httpx.Response(201, json=[json.loads(request.content)])
            if request.url.path.endswith("publication_reviews"):
                act = request.url.params.get("action")
                if act == "eq.suspect" and request.url.params.get("publication_id") == "gt.0":
                    return httpx.Response(
                        200,
                        json=[{"publication_id": 1, "job_url": ZOHO_URL, "checked_at": "2020-01-01T00:00:00+00:00"}],
                    )
                if act == "eq.closed" and request.url.params.get("publication_id") == "gt.0":
                    return httpx.Response(200, json=[{"publication_id": 2}])
                if act == "eq.duplicate" and request.url.params.get("publication_id") == "gt.0":
                    return httpx.Response(200, json=[{"publication_id": 4}])
                return httpx.Response(200, json=[])
            if request.url.path.endswith("jobs_uploadable_wp") and request.url.params["id"] == "gt.0":
                return httpx.Response(
                    200,
                    json=[
                        {"id": 1, "source_table": "jobs", "job_id": 10, "is_synced": True, "expiry_date": None, "job_url": ZOHO_URL, "title": "Eng", "generated_description": ""},
                        {"id": 2, "source_table": "jobs", "job_id": 11, "is_synced": True, "expiry_date": None, "job_url": ZOHO_URL, "title": "Eng", "generated_description": ""},
                        {"id": 3, "source_table": "jobs", "job_id": 12, "is_synced": True, "expiry_date": None, "job_url": dup_url, "title": "Eng", "generated_description": ""},
                        {"id": 4, "source_table": "jobs", "job_id": 13, "is_synced": True, "expiry_date": None, "job_url": dup_url, "title": "Eng", "generated_description": ""},
                    ],
                )
            return httpx.Response(200, json=[])

        db = SyncPostgrestClient(
            "https://example.invalid",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        # First preview: respects prior suspect (>72h -> suspect) and skips already-recorded duplicate/closed.
        preview = run(db, apply=False, repairs=True, check_links=True)
        self.assertEqual(preview["suspect"], 1)
        self.assertEqual(preview.get("duplicate", 0), 0)
        self.assertFalse(any(m[0] in {"POST", "PATCH", "DELETE"} for m in methods))

        # Apply refreshes suspect via PATCH (never DELETE+INSERT) and skips duplicate/closed POSTs.
        methods.clear()
        run(db, apply=True, repairs=True, check_links=True)
        self.assertEqual([m[0] for m in methods if m[0] in {"POST", "PATCH", "DELETE"}], ["PATCH"])


if __name__ == "__main__":
    unittest.main()
