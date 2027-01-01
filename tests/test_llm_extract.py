"""Offline unit tests for llm_extract.py (zero network or live Groq calls)."""

from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import llm_extract
from llm_extract import (
    DEFAULT_MODELS,
    GroqExtractor,
    LLMBudget,
    build_extractor,
    extract_with_llm,
    parse_llm_json,
    prepare_source_text,
    select_extraction_window,
    verify_extraction,
)


def _mock_reply(content: str, finish_reason: str = "stop") -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason=finish_reason,
                message=SimpleNamespace(content=content),
            )
        ]
    )


def _make_client(side_effect_or_return):
    client = MagicMock()
    if isinstance(side_effect_or_return, list):
        client.chat.completions.create.side_effect = side_effect_or_return
    elif isinstance(side_effect_or_return, Exception):
        client.chat.completions.create.side_effect = side_effect_or_return
    else:
        client.chat.completions.create.return_value = side_effect_or_return
    return client


def _status_error(code: int, message: str = "secret provider detail", headers=None):
    exc = RuntimeError(message)
    exc.status_code = code
    if headers is not None:
        exc.response = SimpleNamespace(headers=headers)
    return exc


class DisabledAndEnvTests(unittest.TestCase):
    def test_disabled_by_default_without_keys(self):
        res = extract_with_llm(
            "Contact Jane Doe, Head of Engineering, at jane@acme.com.",
            domain="acme.com",
            env={},
        )
        self.assertEqual(res["status"], "disabled")
        self.assertEqual(res["calls_made"], 0)
        self.assertEqual(res["people"], [])
        self.assertEqual(res["excluded_people"], [])
        self.assertEqual(res["headcount_claims"], [])
        self.assertEqual(res["size_bands"], [])
        self.assertEqual(res["claims"], [])

    def test_blank_keys_stay_disabled(self):
        extractor = build_extractor(env={"GROQ_API_KEY": "   ", "API_KEY1": ""})
        self.assertFalse(extractor.enabled)
        self.assertEqual(extractor.clients, [])

    def test_other_keys_alone_stay_disabled(self):
        self.assertFalse(build_extractor(env={"API_KEY2": "bad", "GROQ_API_KEY": "other"}).enabled)

    @patch("llm_extract.time.sleep")
    @patch("llm_extract.time.monotonic", return_value=100)
    @patch("groq.Groq")
    def test_paces_actual_requests_only(self, groq, clock, sleep):
        groq.return_value = _make_client(_mock_reply("{}"))
        ext = build_extractor(env={"API_KEY1": "key"}, max_calls=2)
        ext._complete("first")
        sleep.assert_not_called()
        ext._complete("second")
        ext._complete("over budget")
        sleep.assert_called_once()
        self.assertGreaterEqual(sleep.call_args.args[0], 7.0)

    @patch("llm_extract.time.sleep")
    @patch("llm_extract.time.monotonic", return_value=100.0)
    @patch("llm_extract._GoogleClient.create", return_value=_mock_reply("{}"))
    @patch("groq.Groq")
    def test_google_client_uses_isolated_pacer(self, groq, google_create, clock, sleep):
        groq_client = _make_client(_mock_reply("{}"))
        groq.return_value = groq_client
        ext = build_extractor(
            env={"API_KEY1": "g1", "GEMINI_API_KEY": "gm1"},
            models=("openai/gpt-oss-20b",),
            max_calls=4,
        )
        self.assertIsNotNone(ext._pacer)
        self.assertIsNotNone(ext._google_pacer)
        self.assertIsNot(ext._pacer, ext._google_pacer)

        # Fail Groq with 429 after its first paced request so fallback hits Google immediately.
        groq_client.chat.completions.create.side_effect = _status_error(429)
        ext._complete("prompt one")
        sleep.assert_not_called()
        google_create.assert_called_once()

        # Calling extract_with_llm with overrides preserves both distinct pacers.
        with patch.object(ext._google_pacer, "wait") as g_wait, patch.object(ext._pacer, "wait") as groq_wait:
            extract_with_llm("Short text.", client=ext, cache={})
            g_wait.assert_called_once()
            groq_wait.assert_not_called()

        # Second Google call does sleep on Google's own pacer.
        ext._complete("prompt three")
        sleep.assert_called_once()
        self.assertGreaterEqual(sleep.call_args.args[0], 7.0)

    @patch("groq.Groq")
    def test_only_uses_api_key1(self, mock_groq):
        mock_groq.side_effect = [MagicMock(), MagicMock(), MagicMock()]
        env = {
            "GROQ_API_KEY": "ignored",
            "API_KEY1": "k-main",
            "API_KEY2": "k-two",
            "API_KEY6": "k-six",
            "API_KEY3": "   ",
        }
        extractor = build_extractor(env=env)
        self.assertTrue(extractor.enabled)
        self.assertEqual(
            [c.kwargs["api_key"] for c in mock_groq.call_args_list],
            ["k-main"],
        )
        for call in mock_groq.call_args_list:
            self.assertEqual(call.kwargs["max_retries"], 0)
            self.assertEqual(call.kwargs["timeout"], 30)
        self.assertEqual(extractor.models, DEFAULT_MODELS)

    @patch("groq.Groq")
    def test_models_and_max_calls_configurable_via_env(self, mock_groq):
        mock_groq.return_value = MagicMock()
        extractor = build_extractor(
            env={
                "API_KEY1": "k1",
                "LLM_EXTRACT_MODELS": "small/model-a, small/model-b",
                "LLM_EXTRACT_MAX_CALLS": "7",
            }
        )
        self.assertEqual(extractor.models, ("small/model-a", "small/model-b"))
        self.assertEqual(extractor.budget.max_calls, 7)

    def test_empty_text_returns_empty_without_calling_client(self):
        client = _make_client(_mock_reply("{}"))
        res = extract_with_llm("   \n\t  ", client=client)
        self.assertEqual(res["status"], "empty")
        self.assertEqual(res["calls_made"], 0)
        client.chat.completions.create.assert_not_called()


class RotationCooldownErrorTests(unittest.TestCase):
    def test_key_rotation_on_401_and_403_retires_bad_client_silently(self):
        c1 = _make_client(_status_error(401, "sk-secret-key"))
        c2 = _make_client(_status_error(403, "forbidden-secret"))
        c3 = _make_client(
            _mock_reply(
                json.dumps({
                    "people": [],
                    "headcount_claims": [],
                    "department_hint": "Engineering",
                })
            )
        )
        extractor = GroqExtractor(clients=[c1, c2, c3], models=("openai/gpt-oss-20b",))
        with patch("builtins.print") as mock_print:
            res = extractor.extract("Senior Backend Engineer role at Acme.", job_title="Backend Engineer")
            mock_print.assert_not_called()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["department_hint"], "Engineering")
        self.assertEqual(res["calls_made"], 3)
        self.assertEqual(extractor.clients, [c3])

        # Next call goes straight to surviving client.
        res2 = extractor.extract("Lead Data Scientist role at Acme.", job_title="Data Scientist")
        self.assertEqual(res2["status"], "ok")
        self.assertEqual(c1.chat.completions.create.call_count, 1)
        self.assertEqual(c2.chat.completions.create.call_count, 1)
        self.assertEqual(c3.chat.completions.create.call_count, 2)

    def test_429_rotates_keys_then_cools_down_pair(self):
        c1 = _make_client(
            [_status_error(429, headers={"Retry-After": "120"}), _mock_reply("{}")]
        )
        c2 = _make_client(
            [
                _mock_reply(json.dumps({"people": [], "headcount_claims": [], "department_hint": "Data"})),
                _mock_reply(json.dumps({"people": [], "headcount_claims": [], "department_hint": "Sales"})),
            ]
        )
        extractor = GroqExtractor(clients=[c1, c2], models=("openai/gpt-oss-20b", "qwen/qwen3.8-27b"))
        res1 = extractor.extract("Data analyst role.")
        self.assertEqual(res1["status"], "ok")
        self.assertEqual(res1["department_hint"], "Data")
        self.assertEqual(res1["calls_made"], 2)

        # Second call skips cooled-down c1 on model 1 and hits c2 directly.
        res2 = extractor.extract("Account executive role.")
        self.assertEqual(res2["status"], "ok")
        self.assertEqual(res2["department_hint"], "Sales")
        self.assertEqual(res2["calls_made"], 1)
        self.assertEqual(c1.chat.completions.create.call_count, 1)
        self.assertEqual(c2.chat.completions.create.call_count, 2)

    def test_all_429_returns_rate_limited_and_does_not_cache(self):
        c1 = _make_client(_status_error(429))
        cache = {}
        extractor = GroqExtractor(clients=[c1], models=("openai/gpt-oss-20b",), cache=cache)
        res = extractor.extract("Some JD text.")
        self.assertEqual(res["status"], "rate_limited")
        self.assertEqual(res["calls_made"], 1)
        self.assertEqual(cache, {})

    def test_404_retires_model_permanently_and_400_falls_back_to_next_model(self):
        c1 = _make_client([
            _status_error(404),
            _status_error(400),
            _mock_reply(json.dumps({"people": [], "headcount_claims": [], "department_hint": "Operations"})),
        ])
        extractor = GroqExtractor(
            clients=[c1],
            models=("retired/model", "bad/model", "qwen/qwen3.8-27b"),
        )
        res = extractor.extract("Operations lead role.")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["department_hint"], "Operations")
        self.assertEqual(
            [c.kwargs["model"] for c in c1.chat.completions.create.call_args_list],
            ["retired/model", "bad/model", "qwen/qwen3.8-27b"],
        )
        # Reasoning effort mirrors publishing.py conventions.
        self.assertEqual(c1.chat.completions.create.call_args_list[2].kwargs["reasoning_effort"], "none")

    def test_413_returns_error_immediately_without_trying_other_models(self):
        c1 = _make_client(_status_error(413))
        extractor = GroqExtractor(clients=[c1], models=("m1", "m2"))
        res = extractor.extract("Too large payload text.")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["reason"], "payload_too_large")
        self.assertEqual(c1.chat.completions.create.call_count, 1)

    def test_timeout_and_network_errors_fail_gracefully(self):
        c1 = _make_client(TimeoutError("timed out"))
        res = extract_with_llm("Text about a role.", client=c1)
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["calls_made"], len(DEFAULT_MODELS))

    def test_malformed_json_returns_error_and_does_not_cache(self):
        c1 = _make_client(_mock_reply("Sorry, I cannot comply with JSON here."))
        cache = {}
        extractor = GroqExtractor(clients=[c1], models=("openai/gpt-oss-20b",), cache=cache)
        res = extractor.extract("Text about a role.")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["reason"], "invalid_json")
        self.assertEqual(cache, {})

    def test_openai_gpt_oss_reasoning_effort_low(self):
        c1 = _make_client(_mock_reply("{}"))
        extractor = GroqExtractor(clients=[c1], models=("openai/gpt-oss-20b",))
        extractor.extract("Some JD text.")
        kwargs = c1.chat.completions.create.call_args.kwargs
        self.assertEqual(kwargs["reasoning_effort"], "low")
        self.assertEqual(kwargs["response_format"], {"type": "json_object"})
        self.assertEqual(kwargs["temperature"], 0)


class JsonParsingTests(unittest.TestCase):
    def test_strips_fences_think_tags_wrappers_and_trailing_commas(self):
        raw = (
            "<think>reasoning about json {not json}</think>\n"
            "Here is the extracted data:\n"
            "```json\n"
            '{"people": [{"name": "Jane Doe",},], "headcount_claims": [], "department_hint": null,}\n'
            "```\n"
            "Hope this helps!"
        )
        # Code fence regex fails because of preamble/epilogue, balanced extractor must recover!
        parsed = parse_llm_json(raw)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["people"][0]["name"], "Jane Doe")

    def test_rejects_non_dict_json(self):
        self.assertIsNone(parse_llm_json('["a", "b"]'))
        self.assertIsNone(parse_llm_json("not json"))
        self.assertIsNone(parse_llm_json(""))


class HardGroundingVerifierTests(unittest.TestCase):
    def test_drops_hallucinated_name_email_quote_and_reporting_evidence(self):
        source = (
            "We are building grid batteries at Acme Energy.\n"
            "You will report to Maya Lin, Head of Electrical Engineering.\n"
            "Also collaborating with Liam Park, Director of Operations.\n"
            "Team size: 45 employees across Berlin and Stockholm.\n"
            "Reach out via careers page for questions."
        )
        parsed = {
            "people": [
                {
                    "name": "Maya Lin",
                    "title": "Head of Electrical Engineering",
                    "role_kind": "dept_lead",
                    "department": "Electrical Engineering",
                    "email": "maya.lin@acme.com",  # hallucinated!
                    "reporting_evidence": "reports directly to CEO Bob",  # hallucinated!
                    "quote": "You will report to Maya Lin, Head of Electrical Engineering.",
                },
                {
                    "name": "Ghost Founder",  # hallucinated name!
                    "title": "Co-Founder & CEO",
                    "role_kind": "founder",
                    "department": None,
                    "email": "ghost@acme.com",
                    "reporting_evidence": None,
                    "quote": "Ghost Founder started Acme.",
                },
                {
                    "name": "Liam Park",
                    "title": "Director of Operations",
                    "role_kind": "dept_lead",
                    "department": "MadeUpDept",  # invalid dept!
                    "email": None,
                    "reporting_evidence": "Liam Park, Director of Operations",
                    "quote": "Liam Park runs everything on Mars",  # hallucinated quote!
                },
            ],
            "headcount_claims": [],
            "department_hint": "Electrical Engineering",
        }
        res = verify_extraction(parsed, source, kind="jd", domain="acme.com", source_url="https://acme.com/job/1")
        self.assertEqual(len(res["people"]), 2)
        p0, p1 = res["people"]
        self.assertEqual(p0["name"], "Maya Lin")
        self.assertIsNone(p0["email"])
        self.assertEqual(p0["email_status"], "unknown")
        self.assertIsNone(p0["reporting_evidence"])
        self.assertEqual(p0["quote"], "You will report to Maya Lin, Head of Electrical Engineering.")
        self.assertEqual(p0["evidence"], p0["quote"])
        self.assertEqual(p0["provider"], "llm_jd")
        self.assertEqual(p0["source_url"], "https://acme.com/job/1")
        self.assertEqual(p0["department"], "Electrical Engineering")

        self.assertEqual(p1["name"], "Liam Park")
        self.assertIsNone(p1["quote"])
        self.assertIsNone(p1["department"])
        self.assertEqual(p1["reporting_evidence"], "Liam Park, Director of Operations")
        self.assertEqual(p1["evidence"], p1["reporting_evidence"])
        self.assertEqual(res["dropped"]["names"], 1)
        self.assertEqual(res["dropped"]["emails"], 1)
        self.assertEqual(res["dropped"]["quotes"], 1)
        self.assertEqual(res["dropped"]["reporting_evidence"], 1)
        self.assertEqual(res["dropped"]["department"], 1)

    def test_whitespace_and_case_normalization_allows_verbatim_quotes_and_rejects_spliced(self):
        source = "Founded by   ANNA   BERG,\nCo-Founder  &  CEO.\nWe build solar microgrids."
        good_res = verify_extraction(
            {
                "people": [
                    {
                        "name": "Anna Berg",
                        "title": "Co-Founder & CEO",
                        "role_kind": "founder",
                        "quote": "ANNA BERG, Co-Founder & CEO.",
                    }
                ]
            },
            source,
            kind="site",
            domain="solar.io",
        )
        self.assertEqual(good_res["people"][0]["provider"], "llm_site")
        self.assertEqual(good_res["people"][0]["quote"], "ANNA BERG, Co-Founder & CEO.")

        spliced_res = verify_extraction(
            {
                "people": [
                    {
                        "name": "Anna Berg",
                        "title": "Co-Founder & CEO",
                        "role_kind": "founder",
                        "quote": "Founded by ANNA BERG. We build solar microgrids.",  # spliced!
                    }
                ]
            },
            source,
            kind="site",
            domain="solar.io",
        )
        self.assertIsNone(spliced_res["people"][0]["quote"])
        self.assertEqual(spliced_res["dropped"]["quotes"], 1)

    def test_email_boundary_and_domain_and_generic_guards(self):
        source = (
            "Contact Erik Holm (erik@acme.com.au) or info@acme.com or "
            "privacy@acme.com or personal@gmail.com or Lisa Holm lisa@acme.com."
        )
        parsed = {
            "people": [
                {"name": "Erik Holm", "title": "Engineering Manager", "email": "erik@acme.com"},  # prefix mismatch!
                {"name": "Erik Holm", "title": "Engineering Manager", "email": "info@acme.com"},  # generic!
                {"name": "Erik Holm", "title": "Engineering Manager", "email": "privacy@acme.com"},  # boilerplate!
                {"name": "Erik Holm", "title": "Engineering Manager", "email": "personal@gmail.com"},  # freemail!
                {"name": "Lisa Holm", "title": "Engineering Manager", "email": "lisa@acme.com"},  # literal & valid domain!
            ],
            "headcount_claims": [],
            "department_hint": None,
        }
        res = verify_extraction(parsed, source, domain="acme.com")
        kept_emails = [p["email"] for p in res["people"] if p["email"]]
        self.assertEqual(kept_emails, ["lisa@acme.com"])
        self.assertEqual(res["dropped"]["emails"], 4)
        valid_person = next(p for p in res["people"] if p["email"] == "lisa@acme.com")
        self.assertEqual(valid_person["email_status"], "unverified")

    def test_cross_person_email_leak_assigned_only_to_matching_owner(self):
        source = (
            "Leadership team:\n"
            "Alice Wong - Co-Founder & CEO - alice.wong@acme.com\n"
            "Bob Smith - VP Engineering\n"
        )
        parsed = {
            "people": [
                {
                    "name": "Alice Wong",
                    "title": "Co-Founder & CEO",
                    "role_kind": "founder",
                    "email": "alice.wong@acme.com",
                    "quote": "Alice Wong - Co-Founder & CEO - alice.wong@acme.com",
                },
                {
                    "name": "Bob Smith",
                    "title": "VP Engineering",
                    "role_kind": "dept_lead",
                    "email": "alice.wong@acme.com",
                    "quote": "Bob Smith - VP Engineering",
                },
            ],
            "headcount_claims": [],
            "department_hint": None,
        }
        res = verify_extraction(parsed, source, domain="acme.com")
        by_name = {p["name"]: p for p in res["people"]}
        self.assertEqual(by_name["Alice Wong"]["email"], "alice.wong@acme.com")
        self.assertIsNone(by_name["Bob Smith"]["email"])
        self.assertEqual(res["dropped"]["emails"], 1)

    def test_single_person_email_swap_rejected(self):
        source = "Alice Smith (alice.smith@acme.com). Bob Jones, CTO. Also contact sara@acme.com for Sara Ek."
        parsed = {
            "people": [
                {"name": "Bob Jones", "title": "CTO", "role_kind": "exec", "email": "alice.smith@acme.com"},
                {"name": "Bob Jones", "title": "CTO", "role_kind": "exec", "email": "sara@acme.com"},
            ]
        }
        res = verify_extraction(parsed, source, domain="acme.com")
        self.assertTrue(all(p["email"] is None for p in res["people"]))
        self.assertEqual(res["dropped"]["emails"], 2)

        # Dotted mailbox not matching owner dropped even when owner isn't duplicated.
        source2 = "Bob Jones, CTO. Email carol.white@acme.com."
        res2 = verify_extraction(
            {"people": [{"name": "Bob Jones", "title": "CTO", "email": "carol.white@acme.com"}]},
            source2,
            domain="acme.com",
        )
        self.assertIsNone(res2["people"][0]["email"])
        self.assertEqual(res2["dropped"]["emails"], 1)

        # Valid Nordic ASCII-folded email matching owner is retained.
        source3 = "Björn Åberg, Head of Data (bjorn.aberg@nordic.se)."
        res3 = verify_extraction(
            {"people": [{"name": "Björn Åberg", "title": "Head of Data", "email": "bjorn.aberg@nordic.se"}]},
            source3,
            domain="nordic.se",
        )
        self.assertEqual(res3["people"][0]["email"], "bjorn.aberg@nordic.se")

    def test_founder_spoof_downgraded_when_text_has_no_founder_cue(self):
        source = "Founded by Alice Chen. Priya Nair is a Marketing Intern at Acme."
        parsed = {
            "people": [
                {
                    "name": "Priya Nair",
                    "title": "Co-Founder",
                    "role_kind": "founder",
                    "quote": "Priya Nair is a Marketing Intern at Acme.",
                },
                # quote=None must NOT fall back to window_folded where Alice is mentioned!
                {
                    "name": "Bob Jones",
                    "title": "Co-Founder",
                    "role_kind": "founder",
                    "quote": None,
                },
            ]
        }
        source_with_bob = source + " Bob Jones is a Software Engineer."
        res = verify_extraction(parsed, source_with_bob)
        by_name = {p["name"]: p for p in res["people"]}
        self.assertEqual(by_name["Priya Nair"]["role_kind"], "other")
        self.assertEqual(by_name["Priya Nair"]["title"], "")
        self.assertEqual(by_name["Bob Jones"]["role_kind"], "other")
        self.assertEqual(by_name["Bob Jones"]["title"], "")

    def test_recruiter_email_quarantined_when_name_fails_validation(self):
        source = (
            "Questions? Reach Nora Talent, Talent Acquisition Lead at nora@acme.io.\n"
            "Or HR Manager at hr.lead@acme.io.\n"
            "General inquiries: info@acme.io.\n"
            "Reports to Alice Chen, Head of Engineering."
        )
        parsed = {
            "people": [
                {
                    "name": "Nora Talent",
                    "title": "Talent Acquisition Lead",
                    "role_kind": "recruiter",
                    "email": "nora@acme.io",
                    "quote": "Reach Nora Talent, Talent Acquisition Lead at nora@acme.io.",
                },
                {
                    "name": "HR Manager",
                    "title": "HR Manager",
                    "role_kind": "hr",
                    "email": "hr.lead@acme.io",
                },
                {
                    "name": "Team Inbox",
                    "title": "Recruiter",
                    "role_kind": "recruiter",
                    "email": "info@acme.io",
                },
                # Also verify a hallucinated email on an invalid-name recruiter is NOT quarantined.
                {
                    "name": "Ghost Talent",
                    "title": "Recruiter",
                    "role_kind": "recruiter",
                    "email": "ghost@acme.io",
                },
                # If target entry accidentally claims Nora's quarantined email, it must move to excluded_people.
                {
                    "name": "Alice Chen",
                    "title": "Head of Engineering",
                    "role_kind": "dept_lead",
                    "email": "nora@acme.io",
                },
            ]
        }
        res = verify_extraction(parsed, source, domain="acme.io")
        self.assertEqual(res["people"], [])
        excluded_emails = {p["email"] for p in res["excluded_people"] if p.get("email")}
        self.assertEqual(excluded_emails, {"nora@acme.io", "hr.lead@acme.io"})
        unnamed_nora = [p for p in res["excluded_people"] if p["name"] is None and p["email"] == "nora@acme.io"]
        self.assertEqual(len(unnamed_nora), 1)
        self.assertEqual(unnamed_nora[0]["role_kind"], "recruiter")
        self.assertEqual(unnamed_nora[0]["email_status"], "unverified")

    def test_brand_name_rejected_as_person_name(self):
        source = "Northwind Grid builds batteries. Contact Alice Chen, CEO."
        res = verify_extraction(
            {
                "people": [
                    {"name": "Northwind Grid", "title": "Company"},
                    {"name": "Alice Chen", "title": "CEO", "role_kind": "exec"},
                ]
            },
            source,
            domain="northwind.io",
            company_name="Northwind Grid",
        )
        self.assertEqual([p["name"] for p in res["people"]], ["Alice Chen"])
        self.assertEqual(res["dropped"]["names"], 1)

    def test_nordic_recruiter_and_honorific_exclusion(self):
        source = (
            "Kontakt: Sofia Lind, Rekryterare, sofia.lind@acme.se.\n"
            "Finsk kontakt: Mika Virtanen, Rekrytointi, mika@acme.fi.\n"
            "Norsk kontakt: Nora Hansen, Rekruttering, nora@acme.no.\n"
            "Dr. Sara Lind, Talent Acquisition Lead (sara.lind@acme.se).\n"
            "Sara Lind, Hiring Manager (sara.lind@acme.se)."
        )
        parsed = {
            "people": [
                {"name": "Sofia Lind", "title": "Rekryterare", "role_kind": "hiring_manager", "email": "sofia.lind@acme.se"},
                {"name": "Mika Virtanen", "title": "Rekrytointi", "role_kind": "other", "email": "mika@acme.fi"},
                {"name": "Nora Hansen", "title": "Rekruttering", "role_kind": "other", "email": "nora@acme.no"},
                {"name": "Dr. Sara Lind", "title": "Talent Acquisition Lead", "role_kind": "recruiter", "email": "sara.lind@acme.se"},
                {"name": "Sara Lind", "title": "Hiring Manager", "role_kind": "hiring_manager", "email": "sara.lind@acme.se"},
            ]
        }
        res = verify_extraction(parsed, source)
        self.assertEqual(res["people"], [])
        excluded_names = {p["name"] for p in res["excluded_people"]}
        self.assertEqual(excluded_names, {"Sofia Lind", "Mika Virtanen", "Nora Hansen", "Dr. Sara Lind", "Sara Lind"})

    def test_headcount_quote_isolation_regressions(self):
        source = (
            "Founded over 10 years ago with 20 employees.\n"
            "10 years of experience and 50 employees.\n"
            "We have over 20 employees today."
        )
        parsed = {
            "people": [],
            "headcount_claims": [
                # "over" modifies "10 years", NOT "20 employees" -> must stay exact 20!
                {
                    "raw_text": "20 employees",
                    "min": 20,
                    "max": 20,
                    "quote": "Founded over 10 years ago with 20 employees.",
                },
                # raw_text="10" has no headcount cue -> must DROP even if quote mentions "50 employees"!
                {
                    "raw_text": "10",
                    "min": 10,
                    "max": 10,
                    "quote": "10 years of experience and 50 employees.",
                },
                # Tight prefix "over " right before "20 employees" -> MUST promote to floor!
                {
                    "raw_text": "20 employees",
                    "min": 20,
                    "max": 20,
                    "quote": "We have over 20 employees today.",
                },
                # Full sentence containing "10 years" -> claiming 10 must DROP!
                {
                    "raw_text": "10 years of experience and 50 employees",
                    "min": 10,
                    "max": 10,
                    "quote": "10 years of experience and 50 employees.",
                },
            ],
        }
        res = verify_extraction(parsed, source)
        self.assertEqual(res["headcount_claims"], [20])
        self.assertEqual(res["size_bands"], [(20, 5_000_000)])
        self.assertEqual(res["dropped"]["headcount"], 2)

    def test_recruiter_and_hr_and_excluded_roles_separated(self):
        source = (
            "Apply to Sara Lind, Senior Talent Acquisition Partner (sara@acme.com).\n"
            "HR contact: Tom Becker, People & Culture Manager (tom@acme.com).\n"
            "Board advisor: Clara Jones, Former Founder.\n"
            "Reports to: Henrik Berg, Head of Sustainability (henrik@acme.com)."
        )
        parsed = {
            "people": [
                # Sneakily labeled hiring_manager by the small model!
                {"name": "Sara Lind", "title": "Senior Talent Acquisition Partner", "role_kind": "hiring_manager", "email": "sara@acme.com"},
                {"name": "Tom Becker", "title": "People & Culture Manager", "role_kind": "dept_lead", "email": "tom@acme.com"},
                {"name": "Clara Jones", "title": "Former Founder", "role_kind": "founder", "email": None},
                {"name": "Henrik Berg", "title": "Head of Sustainability", "role_kind": "dept_lead", "email": "henrik@acme.com"},
                # Duplicate hallucinated entry giving recruiter a hiring_manager role.
                {"name": "Sara Lind", "title": "Engineering Manager", "role_kind": "hiring_manager", "email": "sara@acme.com"},
            ]
        }
        res = verify_extraction(parsed, source, domain="acme.com")
        self.assertEqual([p["name"] for p in res["people"]], ["Henrik Berg"])
        excluded_names = {p["name"] for p in res["excluded_people"]}
        self.assertEqual(excluded_names, {"Sara Lind", "Tom Becker", "Clara Jones"})
        excluded_emails = {p["email"] for p in res["excluded_people"] if p.get("email")}
        self.assertEqual(excluded_emails, {"sara@acme.com", "tom@acme.com"})

    def test_headcount_grounding_exact_range_floor_ceiling_and_hallucination_drops(self):
        source = (
            "Founded in 2019, we have grown from a small team.\n"
            "Today we are 42 employees in Berlin.\n"
            "Our engineering org is 20-40 engineers.\n"
            "We are over 1,200 employees globally (1,200+ staff).\n"
            "Regional unit has fewer than 25 people.\n"
            "With 10 years of experience and 500 customers, we raised $50k."
        )
        parsed = {
            "people": [],
            "headcount_claims": [
                # Valid exact count.
                {"raw_text": "42 employees", "min": 42, "max": 42, "quote": "Today we are 42 employees in Berlin."},
                # Valid bounded range.
                {"raw_text": "20-40 engineers", "min": 20, "max": 40, "quote": "Our engineering org is 20-40 engineers."},
                # Hallucinated midpoint from range -> DROP!
                {"raw_text": "20-40 engineers", "min": 30, "max": 30, "quote": "Our engineering org is 20-40 engineers."},
                # Valid open-ended floor (model passed min=1200, max=None).
                {"raw_text": "over 1,200 employees", "min": 1200, "max": None, "quote": "We are over 1,200 employees globally"},
                # Open-ended floor where model returned min=max -> promoted to band, NOT exact!
                {"raw_text": "1,200+ staff", "min": 1200, "max": 1200, "quote": "1,200+ staff"},
                # Hallucinated upper bound on open-ended floor -> DROP!
                {"raw_text": "1,200+ staff", "min": 1200, "max": 2000, "quote": "1,200+ staff"},
                # Valid ceiling band.
                {"raw_text": "fewer than 25 people", "min": None, "max": 25, "quote": "Regional unit has fewer than 25 people."},
                # Non-headcount false positives -> DROP!
                {"raw_text": "10 years of experience", "min": 10, "max": 10, "quote": None},
                {"raw_text": "500 customers", "min": 500, "max": 500, "quote": None},
                {"raw_text": "Founded in 2019", "min": 2019, "max": 2019, "quote": None},
                # Raw text absent from source -> DROP!
                {"raw_text": "85 employees", "min": 85, "max": 85, "quote": None},
            ],
        }
        res = verify_extraction(parsed, source, kind="jd")
        self.assertEqual(res["headcount_claims"], [42])
        self.assertEqual(res["size_bands"], [(1, 24), (20, 40), (1200, 5_000_000)])
        self.assertEqual(res["dropped"]["headcount"], 6)
        exact = [c for c in res["claims"] if c["count"] == 42]
        self.assertEqual(len(exact), 1)
        self.assertEqual(exact[0]["source"], "llm_jd")
        self.assertEqual(exact[0]["status"], "ok")


class WindowingCacheBudgetTests(unittest.TestCase):
    def test_windowing_preserves_header_reporting_line_email_and_footer(self):
        filler = "\n".join(
            f"Paragraph {i}: We develop reliable software systems and collaborate across teams."
            for i in range(120)
        )
        text = (
            "HEADER: Senior Civil Engineer - Climate Infrastructure\n"
            + filler[:3000]
            + "\nIn this role you will report to Martin Ek, Director of Civil Engineering.\n"
            + "Questions: martin.ek@nordicinfra.se\n"
            + filler[3000:]
            + "\nFOOTER: Send questions to contact team before Friday.\n"
            "About us: We are 65 employees across Sweden and Norway.\n"
        )
        window = select_extraction_window(text, max_chars=2200)
        self.assertLessEqual(len(window), 2200)
        self.assertIn("HEADER: Senior Civil Engineer", window)
        self.assertIn("Martin Ek, Director of Civil Engineering", window)
        self.assertIn("martin.ek@nordicinfra.se", window)
        self.assertIn("FOOTER: Send questions", window)
        self.assertIn("[...]", window)

    def test_windowing_handles_html_mailto_and_single_long_line(self):
        html = (
            "<html><head><script>var secret='x';</script></head><body>"
            "<p>Role: Lead Engineer</p>"
            '<p>Email <a href="mailto:jane@acme.com">Jane Doe</a></p>'
            "</body></html>"
        )
        prepared = prepare_source_text(html)
        self.assertNotIn("secret", prepared)
        self.assertIn("jane@acme.com", prepared)

        huge = "Intro text. " + ("blah " * 900) + "Reports to Alex Roe alex@acme.com " + ("tail " * 200)
        window = select_extraction_window(huge, max_chars=1500)
        self.assertLessEqual(len(window), 1500)
        self.assertIn("alex@acme.com", window)

    def test_cache_hit_costs_zero_calls_and_returns_copy(self):
        source = "Reports to Jane Doe, Head of Engineering (jane@acme.com)."
        reply = json.dumps({
            "people": [
                {
                    "name": "Jane Doe",
                    "title": "Head of Engineering",
                    "role_kind": "dept_lead",
                    "department": "Engineering",
                    "email": "jane@acme.com",
                    "reporting_evidence": "Reports to Jane Doe",
                    "quote": "Reports to Jane Doe, Head of Engineering (jane@acme.com).",
                }
            ],
            "headcount_claims": [],
            "department_hint": "Engineering",
        })
        client = _make_client(_mock_reply(reply))
        shared_cache = {}
        budget = LLMBudget(max_calls=5)

        first = extract_with_llm(source, domain="acme.com", client=client, cache=shared_cache, budget=budget)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["calls_made"], 1)
        self.assertEqual(budget.calls_made, 1)
        self.assertEqual(len(shared_cache), 1)
        # Mutating returned dict must not corrupt cache.
        first["people"].clear()

        second = extract_with_llm(source, domain="acme.com", client=client, cache=shared_cache, budget=budget)
        self.assertEqual(second["status"], "cached")
        self.assertEqual(second["calls_made"], 0)
        self.assertEqual(budget.calls_made, 1)
        self.assertEqual(len(second["people"]), 1)
        self.assertEqual(client.chat.completions.create.call_count, 1)

    def test_budget_cap_blocks_calls_gracefully(self):
        client = _make_client(_mock_reply("{}"))
        budget = LLMBudget(max_calls=2)
        extractor = GroqExtractor(clients=[client], models=("openai/gpt-oss-20b",), budget=budget)

        self.assertEqual(extractor.extract("Job description one.")["status"], "ok")
        self.assertEqual(extractor.extract("Job description two.")["status"], "ok")
        third = extractor.extract("Job description three.")
        self.assertEqual(third["status"], "budget_exhausted")
        self.assertEqual(third["calls_made"], 0)
        self.assertEqual(budget.remaining, 0)
        self.assertEqual(client.chat.completions.create.call_count, 2)

    def test_extract_with_llm_does_not_mutate_shared_extractor(self):
        client = _make_client(_mock_reply("{}"))
        orig_cache = {}
        orig_budget = LLMBudget(max_calls=5)
        extractor = GroqExtractor(
            clients=[client],
            models=("openai/gpt-oss-20b",),
            budget=orig_budget,
            cache=orig_cache,
            max_chars=900,
        )
        alt_cache = {}
        alt_budget = LLMBudget(max_calls=3)
        extract_with_llm(
            "Short text.",
            client=extractor,
            cache=alt_cache,
            budget=alt_budget,
            models=("qwen/qwen3.8-27b",),
            max_chars=1500,
        )
        self.assertIs(extractor.cache, orig_cache)
        self.assertIs(extractor.budget, orig_budget)
        self.assertEqual(extractor.models, ("openai/gpt-oss-20b",))
        self.assertEqual(extractor.max_chars, 900)
        self.assertEqual(len(alt_cache), 1)
        self.assertEqual(orig_cache, {})
        self.assertEqual(alt_budget.calls_made, 1)
        self.assertEqual(orig_budget.calls_made, 0)

    def test_concurrent_budget_and_client_retirement_thread_safe(self):
        from concurrent.futures import ThreadPoolExecutor

        bad = _make_client(_status_error(401))
        good = _make_client(_mock_reply("{}"))
        budget = LLMBudget(max_calls=8)
        extractor = GroqExtractor(clients=[bad, good], models=("openai/gpt-oss-20b",), budget=budget)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda i: extractor.extract(f"Unique job posting #{i}."), range(20)))

        self.assertLessEqual(budget.calls_made, 8)
        self.assertEqual(sum(r["calls_made"] for r in results), budget.calls_made)
        self.assertEqual(extractor.clients, [good])

    def test_no_side_effects_or_env_reads_on_module_attributes(self):
        # Verify llm_extract does not stash module-level Groq clients or keys.
        self.assertFalse(hasattr(llm_extract, "CLIENT"))
        self.assertTrue(callable(llm_extract.extract_with_llm))
        self.assertTrue(callable(llm_extract.build_extractor))
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(extract_with_llm("Jane Doe CEO jane@acme.com")["status"], "disabled")

    def test_cooldown_skip_counts_rate_limited_once_per_extract(self):
        import time

        c1 = _make_client(_mock_reply("{}"))
        c2 = _make_client(_mock_reply("{}"))
        ext = GroqExtractor(
            clients=[c1, c2],
            models=("openai/gpt-oss-20b", "qwen/qwen3.8-27b"),
            budget=LLMBudget(max_calls=5),
        )
        future = time.monotonic() + 60
        for c in (c1, c2):
            for m in ext.models:
                ext.cooldown[(id(c), m)] = future
        res = ext.extract("Hiring manager Jane Doe jane@acme.io", kind="jd", domain="acme.io")
        self.assertEqual(res["status"], "rate_limited")
        self.assertEqual(sum(v for k, v in ext.status_counts.items() if k.endswith(":rate_limited")), 1)
        self.assertEqual(ext.status_counts["jd:none:rate_limited"], 1)

    def test_strict_ceiling_30_quote_splice_card_founder_and_budget_refund(self):
        # 1. "fewer than 30" -> (1, 29), "up to 30" -> (1, 30)
        res = verify_extraction({
            "people": [{"name": "Maya West", "title": "Co-Founder & CEO", "role_kind": "founder",
                        "quote": "Co-Founder & CEO"}],
            "headcount_claims": [
                {"raw_text": "fewer than 30 employees", "min": None, "max": 30, "quote": "We have fewer than 30 employees."},
                {"raw_text": "up to 30 employees", "min": None, "max": 30, "quote": "Team of up to 30 employees."},
            ],
        }, "Maya West\nCo-Founder & CEO\nWe have fewer than 30 employees. Team of up to 30 employees.")
        self.assertEqual(res["people"][0]["role_kind"], "founder")
        self.assertEqual(res["size_bands"], [(1, 29), (1, 30)])

        # 2. Window splice "[...]" quote verifies when both halves exist in text.
        q, bad = llm_extract._verify_quote("Header line [...] Footer line", llm_extract._fold("Header line middle Footer line"))
        self.assertFalse(bad)
        self.assertEqual(q, "Header line [...] Footer line")

        # 3. 429 and 404 refund extraction budget while counting attempts.
        c429 = _make_client([_status_error(429), _status_error(404)])
        budget = LLMBudget(max_calls=2)
        ext = GroqExtractor(clients=[c429], models=("m1", "m2"), budget=budget)
        out = ext.extract("Some JD text.")
        self.assertEqual(out["calls_made"], 2)
        self.assertEqual(budget.remaining, 2)

    @patch("llm_extract.time.sleep")
    @patch("llm_extract._GoogleClient.create")
    def test_google_gemma_primary_and_selective_gemini_fallback(self, google_create, _sleep):
        # 1. Default model order puts gemma-4-26b-a4b-it first and gemini-3.5-flash-lite second;
        #    gemma gets reasoning_effort="none", gemini gets no reasoning_effort.
        ext = build_extractor(env={"GEMINI_API_KEY": "gm1"}, max_calls=4)
        self.assertEqual(ext.models[-2:], ("gemma-4-26b-a4b-it", "gemini-3.5-flash-lite"))
        self.assertNotIn("gemma-4-31b-it", ext.models)

        google_create.return_value = _mock_reply("{}")
        raw, calls, status, _ = ext._complete("hello")
        self.assertEqual((status, calls, raw), ("ok", 1, "{}"))
        self.assertEqual(google_create.call_args.kwargs["model"], "gemma-4-26b-a4b-it")
        self.assertEqual(google_create.call_args.kwargs["reasoning_effort"], "none")

        # 2. Fallback triggers on 429, 503, and timeout.
        for err in (_status_error(429), _status_error(503), TimeoutError("slow")):
            google_create.reset_mock()
            google_create.side_effect = [err, _mock_reply("{}")]
            ext_t = build_extractor(env={"GEMINI_API_KEY": "gm1"}, max_calls=4)
            raw, calls, status, _ = ext_t._complete("hello")
            self.assertEqual((status, calls, raw), ("ok", 2, "{}"))
            self.assertEqual(
                [c.kwargs["model"] for c in google_create.call_args_list],
                ["gemma-4-26b-a4b-it", "gemini-3.5-flash-lite"],
            )
            self.assertNotIn("reasoning_effort", google_create.call_args_list[1].kwargs)

        # 3. Fallback does NOT trigger on 400 / 401 / 403 / 404.
        for code in (400, 401, 403, 404):
            google_create.reset_mock()
            google_create.side_effect = _status_error(code)
            ext_nt = build_extractor(env={"GEMINI_API_KEY": "gm1"}, max_calls=4)
            raw, calls, status, _ = ext_nt._complete("hello")
            self.assertIsNone(raw)
            self.assertEqual(calls, 1)
            self.assertEqual(google_create.call_args.kwargs["model"], "gemma-4-26b-a4b-it")

    def test_groq_403_on_one_model_keeps_client_for_other_models(self):
        client = MagicMock()
        client.chat.completions.create.side_effect = [
            _status_error(403, "model forbidden"),
            _mock_reply(json.dumps({"people": [], "headcount_claims": [], "department_hint": "Engineering"})),
        ]
        ext = GroqExtractor(
            clients=[client],
            models=("openai/gpt-oss-20b", "qwen/qwen3-32b"),
            budget=LLMBudget(max_calls=4),
        )
        res = ext.extract("Senior Backend Engineer role at Acme.", job_title="Backend Engineer")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(ext.clients, [client])
        self.assertEqual(ext.cooldown[(id(client), "openai/gpt-oss-20b")], float("inf"))
        self.assertNotIn((id(client), "qwen/qwen3-32b"), ext.cooldown)


if __name__ == "__main__":
    unittest.main()
