import importlib
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

import httpx
from postgrest import SyncPostgrestClient

from publishing import Enrichment, publish, description_issue

TEXT = "Design and maintain solar systems for residential customers. " * 8


def client(handler):
    return SyncPostgrestClient(
        "https://example.invalid",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


class EnrichmentTests(unittest.TestCase):
    @patch.dict(os.environ, {"API_KEY1": "bad", "API_KEY2": "good"}, clear=True)
    @patch("publishing.Groq")
    def test_unauthorized_key_retired_across_jobs_and_location_calls(self, groq):
        first, second = MagicMock(), MagicMock()
        groq.side_effect = [first, second]
        error = Exception("private provider response")
        error.status_code = 401
        first.chat.completions.create.side_effect = error
        second.chat.completions.create.return_value.choices[0].finish_reason = "stop"
        second.chat.completions.create.return_value.choices[
            0
        ].message.content = "ROLE\n- Build systems"
        service = Enrichment()
        with patch("builtins.print") as log:
            self.assertEqual(service.complete(TEXT), "ROLE\n- Build systems")
            service.complete("location")
            self.assertNotIn("private", str(log.call_args_list))
        self.assertEqual(first.chat.completions.create.call_count, 1)
        self.assertEqual(second.chat.completions.create.call_count, 2)

    @patch.dict(os.environ, {"API_KEY1": "bad"}, clear=True)
    @patch("publishing.Groq")
    def test_all_unauthorized_holds_jobs(self, groq):
        error = Exception()
        error.status_code = 401
        create = groq.return_value.chat.completions.create
        create.side_effect = error
        service = Enrichment()
        for _ in range(2):
            self.assertEqual(service.description(TEXT), "")
        self.assertEqual(create.call_count, 1)
        self.assertEqual(service.fallbacks, 2)

    @patch.dict(os.environ, {"API_KEY1": "limited"}, clear=True)
    @patch("publishing.Groq")
    def test_rate_limit_uses_next_model_and_cools_down(self, groq):
        error = Exception()
        error.status_code = 429
        create = groq.return_value.chat.completions.create
        reply = MagicMock()
        reply.choices[0].finish_reason = "stop"
        reply.choices[0].message.content = "Mumbai"
        create.side_effect = [error, reply, reply]
        service = Enrichment()
        self.assertEqual(service.complete("location"), "Mumbai")
        self.assertEqual(service.complete("location"), "Mumbai")
        models = [call.kwargs["model"] for call in create.call_args_list]
        self.assertNotEqual(models[0], models[1])
        self.assertEqual(models[1], models[2])

    def test_quality(self):
        self.assertEqual(description_issue("ROLE\n- Develop multi-year strategy for"), "unfinished")
        self.assertEqual(description_issue("ROLE\n- " + TEXT + "\n- ### Company Description"), "boilerplate")
        self.assertEqual(description_issue("ROLE\n- " + TEXT, 1275), "thin")
        self.assertEqual(description_issue("ROLE\n- " + "Vi söker dig som har erfarenhet av att arbeta med oss. " * 10), "language")
        self.assertIsNone(description_issue("ROLE\n- " + TEXT))

    @patch.dict(os.environ, {"API_KEY1":"test"}, clear=True)
    @patch("publishing.Groq")
    def test_truncated_completion_never_published(self, groq):
        response = groq.return_value.chat.completions.create.return_value
        response.choices[0].message.content = "ROLE\n- " + TEXT
        response.choices[0].finish_reason = "length"
        self.assertEqual(Enrichment().description(TEXT), "")

    @patch.dict(os.environ, {}, clear=True)
    def test_invalid_output(self):
        service = Enrichment()
        service.complete = lambda *a, **kw: "No role provided"
        self.assertEqual(service.description(TEXT), "")


@patch.dict(os.environ, {}, clear=True)
class TransferTests(unittest.TestCase):
    def test_both_entry_points_with_real_postgrest_queries(self):
        for module, source in [
            ("level5.level5", "jobs"),
            ("Sustainability.level5_sustain", "jobs_sustain"),
        ]:
            posted = []

            def handler(request):
                params = request.url.params
                if request.method == "DELETE":
                    self.assertEqual(params["source_table"], "eq." + source)
                    return httpx.Response(200, json=[])
                if request.method == "POST":
                    self.assertEqual(params["on_conflict"], "job_id,source_table")
                    self.assertIn(
                        "resolution=ignore-duplicates", request.headers["Prefer"]
                    )
                    posted.extend(json.loads(request.content))
                    return httpx.Response(201, json=posted)
                if request.url.path.endswith("/" + source):
                    self.assertEqual(params["order"], "id.desc")
                    self.assertEqual(params["is_active"].lower(), "eq.true")
                    self.assertTrue(params["published_date"].startswith("gte."))
                    if "id" in params:
                        self.assertEqual(params["id"], "lt.1")
                        return httpx.Response(200, json=[])
                    return httpx.Response(
                        200,
                        json=[
                            dict(
                                id=i,
                                original_description=TEXT if i != 2 else "short",
                                title="Solar Engineer",
                                published_date="2026-12-01",
                                location="Mumbai, India",
                                job_url="https://example.org",
                            )
                            for i in [3, 2, 1]
                        ],
                    )
                self.assertEqual(params["source_table"], "eq." + source)
                return httpx.Response(200, json=[{"job_id": 1}])

            with (
                patch.dict(
                    sys.modules,
                    {"torch": MagicMock(), "sentence_transformers": MagicMock()},
                ),
                patch("supabase.create_client", return_value=client(handler)),
                patch("dotenv.load_dotenv"),
            ):
                script = importlib.import_module(module)
                with patch.object(script.enrichment, "description", return_value="ROLE\n- " + TEXT):
                    stats = script.run_pipeline()
            self.assertEqual(stats["inserted"], 1)
            self.assertEqual(posted[0]["job_id"], 3)
            self.assertEqual(posted[0]["source_table"], source)
            self.assertFalse(posted[0]["is_synced"])
            self.assertTrue(posted[0]["generated_description"].startswith("ROLE"))

    @patch("publishing.time.sleep")
    def test_read_failure_never_treated_as_empty(self, sleep):
        def handler(request):
            if request.method == "DELETE":
                return httpx.Response(200, json=[])
            raise httpx.ConnectError("offline")

        with self.assertRaises(httpx.ConnectError):
            publish(client(handler), "jobs", "*", Enrichment(), None)
        self.assertEqual(sleep.call_count, 4)

    def test_row_rejection_preserves_siblings_and_fails_run(self):
        saved = []

        def handler(request):
            if request.method == "POST":
                rows = json.loads(request.content)
                if any(r["job_id"] == 1 for r in rows):
                    return httpx.Response(
                        409,
                        json={
                            "code": "23503",
                            "message": "foreign key",
                            "details": "",
                            "hint": "",
                        },
                    )
                saved.extend(rows)
                return httpx.Response(201, json=rows)
            if request.url.path.endswith("/jobs") and "id" not in request.url.params:
                return httpx.Response(
                    200, json=[dict(id=i, original_description=TEXT) for i in [2, 1]]
                )
            return httpx.Response(200, json=[])

        with self.assertRaisesRegex(RuntimeError, "1 jobs"):
            publish(
                client(handler),
                "jobs",
                "*",
                Enrichment(),
                lambda r: dict(job_id=r["id"], generated_description="ROLE\n- " + TEXT),
            )
        self.assertEqual([r["job_id"] for r in saved], [2])
