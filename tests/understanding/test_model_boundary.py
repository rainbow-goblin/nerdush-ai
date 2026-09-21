import asyncio
from types import SimpleNamespace
import unittest

from nerdush.contracts.base import JsonObject, canonical_json, strict_json
from nerdush.contracts.composition import ModelCandidate
from nerdush.contracts.intent import ActionRequest
from nerdush.contracts.models import ModelUsage
from nerdush.contracts.policy import OutputPolicy
from nerdush.contracts.understanding import AdaptiveMeaning, UnderstandingPrompt
from nerdush.models.providers import UnderstandingHTTPClient
from nerdush.models.semantic_cache import CachedMeaning, SemanticCacheProbe
from nerdush.models.understanding import SYSTEM, StructuredUnderstanding
from nerdush.observability import logging as runtime_logging
from nerdush.observability.logging import DiagnosticPolicy
from tests.understanding.fixtures import AdaptiveSpy, fixture


class Client:
    def __init__(self, response):
        self.response = response
        self.calls = []
    async def complete_understanding(self, prompt):
        self.calls.append(prompt)
        return self.response


class ModelBoundaryTests(unittest.TestCase):
    def meaning(self):
        return AdaptiveMeaning(status="resolved", kind="conversation", objective="Greeting", confidence=1.0,
                               output=OutputPolicy(language="en"))

    def test_tool_free_structured_call_has_no_execution_surface(self):
        client = Client(self.meaning().canonical_json())
        f = fixture(StructuredUnderstanding(client))
        result = asyncio.run(f.service.resolve(f.turn.model_copy(update={"user_text": "Hello"}), f.f.memory))
        self.assertEqual(result.kind, "conversation")
        self.assertEqual(len(client.calls), 1)
        prompt = client.calls[0]
        self.assertEqual(prompt.tools, ())
        self.assertEqual(UnderstandingPrompt.model_json_schema()["properties"]["tools"]["maxItems"], 0)
        self.assertNotIn("handler_id", prompt.request.canonical_json())
        self.assertNotIn("model_visible", prompt.request.canonical_json())
        self.assertTrue(all(spy.calls == 0 for spy in f.spies))

    def test_invalid_json_unknown_fields_versions_tools_are_rejected(self):
        base = self.meaning().model_dump(mode="json")
        responses = ("not json", "[]", '{"schema_id":"a","schema_id":"b"}',
            canonical_json({**base, "tool_calls": [{"name": "read"}]}),
            canonical_json({**base, "executor": "tool_agent"}),
            canonical_json({**base, "schema_id": "nerdush.adaptive-meaning/v999"}),
            canonical_json({key: value for key, value in base.items() if key != "schema_id"}))
        for text in responses:
            with self.subTest(response=text):
                client = Client(text)
                f = fixture(StructuredUnderstanding(client))
                result = asyncio.run(f.service.resolve(f.turn.model_copy(update={"user_text": "Hello"}), f.f.memory))
                self.assertEqual((result.status, result.kind), ("failed", "clarification"))
                self.assertEqual(len(client.calls), 1)

    def test_classifier_request_and_response_payloads_are_logged_when_enabled(self):
        capture = AdaptiveSpy()
        f = fixture(capture)
        asyncio.run(f.service.resolve(
            f.turn.model_copy(update={"user_text": "Hello"}), f.f.memory))
        request = capture.calls[0]
        meaning = self.meaning()

        class Provider:
            def payload(self, **kwargs):
                Provider.last_payload = {"messages": kwargs["conversation"]}
                return "/classifier", Provider.last_payload

            def measure(self, model, payload):
                return 1

            async def invoke(self, **kwargs):
                return meaning.model_dump(mode="json"), ModelUsage(
                    input_tokens=10, output_tokens=5, cached_input_tokens=0)

        candidate = ModelCandidate(candidate_id="classifier", provider_id="provider",
            model_id="model", context_tokens=1000, input_tokens=900,
            output_tokens=100, timeout_ms=1000)
        client = UnderstandingHTTPClient((candidate,), {"provider": Provider()})
        prompt = UnderstandingPrompt(system=SYSTEM, request=request,
            response_schema=JsonObject.from_value(
                "json-schema/draft-2020-12", AdaptiveMeaning.model_json_schema()))
        previous = runtime_logging._POLICY
        runtime_logging._POLICY = DiagnosticPolicy(
            request_ids=True, model_payloads=True, payload_limit_chars=16384)
        self.addCleanup(setattr, runtime_logging, "_POLICY", previous)

        with self.assertLogs("nerdush.models.providers", level="DEBUG") as captured:
            response = asyncio.run(client.complete_understanding(prompt))
        self.assertEqual(response, meaning.canonical_json())
        rendered = "\n".join(captured.output)
        self.assertIn("LLM_CLASSIFIER_REQUEST", rendered)
        self.assertIn("LLM_CLASSIFIER_RESPONSE", rendered)
        self.assertIn('"kind":"conversation"', rendered)
        messages = Provider.last_payload["messages"]
        self.assertEqual([item["role"] for item in messages], ["system", "user", "user"])
        self.assertEqual(messages[-1]["content"], "Hello")
        envelope = strict_json(messages[1]["content"])
        context = envelope["classifier_context"]
        self.assertNotIn("memory", context)
        self.assertNotIn("selector", messages[1]["content"])
        self.assertIsNone(context["previous_intent"])
        self.assertEqual(context["language"], "en")

    def test_compact_context_exposes_previous_intent_only_with_follow_up_signal(self):
        capture = AdaptiveSpy()
        f = fixture(capture)
        asyncio.run(f.service.resolve(
            f.turn.model_copy(update={"user_text": "Hello"}), f.f.memory))
        request = capture.calls[0].model_copy(update={"prior_intent": f.f.intent})
        self.assertIsNone(UnderstandingHTTPClient._context(request)["previous_intent"])
        follow_up = request.model_copy(update={"follow_up_signals": ("reply",)})
        previous = UnderstandingHTTPClient._context(follow_up)["previous_intent"]
        self.assertEqual(previous["objective"], f.f.intent.objective)
        self.assertEqual(previous["target_ids"], [target.target_id for target in f.f.intent.targets])

    def test_compact_context_keeps_three_pairs_and_omits_long_assistant_output(self):
        capture = AdaptiveSpy()
        f = fixture(capture)
        asyncio.run(f.service.resolve(
            f.turn.model_copy(update={"user_text": "Hello"}), f.f.memory))
        request = capture.calls[0]
        turns = tuple(f.f.prior.model_copy(update={
            "turn_id": f"turn-{number}", "sequence": number,
            "user_text": f"Question {number}",
            "assistant_text": ("A" * 200 if number == 3 else f"Answer {number}"),
        }) for number in range(4))
        request = request.model_copy(update={"memory": request.memory.model_copy(
            update={"turns": turns})})
        context = UnderstandingHTTPClient._context(request, history_turns=3,
            assistant_text_limit_chars=128)
        self.assertEqual([item["user"] for item in context["compact_history"]],
                         ["Question 1", "Question 2", "Question 3"])
        self.assertEqual(context["compact_history"][1]["assistant"], "Answer 2")
        self.assertIn("long assistant response", context["compact_history"][2]["assistant"])
        self.assertNotIn("A" * 129, canonical_json(context))
        self.assertNotIn("ud_analysis", context)
        self.assertNotIn("input_digest", context)

    def test_terminal_or_contract_failure_fails_over_to_next_classifier(self):
        capture = AdaptiveSpy()
        f = fixture(capture)
        asyncio.run(f.service.resolve(
            f.turn.model_copy(update={"user_text": "Hello"}), f.f.memory))
        request = capture.calls[0]
        expected = self.meaning()
        events = []

        class Provider:
            def __init__(self, name, value):
                self.name, self.value = name, value

            def payload(self, **kwargs):
                return "/classifier", {"messages": kwargs["conversation"]}

            def measure(self, model, payload):
                return 1

            async def invoke(self, **kwargs):
                events.append(self.name)
                if isinstance(self.value, Exception):
                    raise self.value
                return self.value, ModelUsage(input_tokens=10, output_tokens=5)

        def candidate(name):
            return ModelCandidate(candidate_id=name, provider_id=name,
                model_id=name, context_tokens=1000, input_tokens=900,
                output_tokens=100, timeout_ms=1000)

        invalid = {**expected.model_dump(mode="json"), "unexpected": True}
        for primary in (ValueError("provider rejected"), invalid):
            with self.subTest(primary=primary):
                events.clear()
                client = UnderstandingHTTPClient(
                    (candidate("primary"), candidate("backup")),
                    {"primary": Provider("primary", primary),
                     "backup": Provider("backup", expected.model_dump(mode="json"))})
                prompt = UnderstandingPrompt(system=SYSTEM, request=request,
                    response_schema=JsonObject.from_value(
                        "json-schema/draft-2020-12", AdaptiveMeaning.model_json_schema()))
                with self.assertLogs("nerdush.models.providers", level="ERROR"):
                    response = asyncio.run(client.complete_understanding(prompt))
                self.assertEqual(response, expected.canonical_json())
                self.assertEqual(events, ["primary", "backup"])

    def test_comparison_models_run_sequentially_without_changing_primary_result(self):
        capture = AdaptiveSpy()
        f = fixture(capture)
        asyncio.run(f.service.resolve(
            f.turn.model_copy(update={"user_text": "Hello"}), f.f.memory))
        request = capture.calls[0]
        primary = self.meaning()
        alternative = primary.model_copy(update={"kind": "query", "objective": "Alternative"})
        events = []

        class Provider:
            def __init__(self, name, value):
                self.name, self.value = name, value

            def payload(self, **kwargs):
                return "/classifier", {"messages": kwargs["conversation"]}

            def measure(self, model, payload):
                return 1

            async def invoke(self, **kwargs):
                events.append(self.name)
                return self.value.model_dump(mode="json"), ModelUsage(
                    input_tokens=10, output_tokens=5, cached_input_tokens=0)

        def candidate(name):
            return ModelCandidate(candidate_id=name, provider_id=name,
                model_id=name, context_tokens=1000, input_tokens=900,
                output_tokens=100, timeout_ms=1000)

        client = UnderstandingHTTPClient((candidate("primary"),), {
            "primary": Provider("primary", primary),
            "comparison-a": Provider("comparison-a", alternative),
            "comparison-b": Provider("comparison-b", primary),
        }, comparison_candidates=(candidate("comparison-a"), candidate("comparison-b")),
            comparison_max_pending=2)
        prompt = UnderstandingPrompt(system=SYSTEM, request=request,
            response_schema=JsonObject.from_value(
                "json-schema/draft-2020-12", AdaptiveMeaning.model_json_schema()))
        previous = runtime_logging._POLICY
        runtime_logging._POLICY = DiagnosticPolicy(
            request_ids=True, timings=True, model_usage=True,
            model_payloads=True, payload_limit_chars=16384)
        self.addCleanup(setattr, runtime_logging, "_POLICY", previous)

        async def run():
            response = await client.complete_understanding(prompt)
            await client.wait_for_comparisons()
            return response

        with self.assertLogs("nerdush.models.providers", level="DEBUG") as captured_logs:
            response = asyncio.run(run())
        self.assertEqual(response, primary.canonical_json())
        self.assertEqual(events, ["primary", "comparison-a", "comparison-b"])
        rendered = "\n".join(captured_logs.output)
        self.assertEqual(rendered.count("LLM_CLASSIFIER_COMPARISON_COMPLETE"), 2)
        self.assertIn("model=comparison-a position=1 equal=False", rendered)
        self.assertIn("model=comparison-b position=2 equal=True", rendered)

    def test_high_confidence_semantic_cache_hit_bypasses_classifier_models(self):
        capture = AdaptiveSpy()
        f = fixture(capture)
        asyncio.run(f.service.resolve(
            f.turn.model_copy(update={"user_text": "Hello"}), f.f.memory))
        request = capture.calls[0]
        meaning = self.meaning()
        entry = CachedMeaning("entry", "signature", meaning, "provider", "model",
                              "openai_responses", "disabled")

        class Cache:
            policy = SimpleNamespace(verification_enabled=False,
                                     verification_max_pending=1)

            async def lookup(self, **kwargs):
                self.lookup_arguments = kwargs
                return SemanticCacheProbe("signature", "query", (1.0,), entry, 0.99)

        class Provider:
            def payload(self, **kwargs):
                return "/classifier", {}

            def measure(self, model, payload):
                return 1

            async def invoke(self, **kwargs):
                raise AssertionError("classifier must not run on a strong cache hit")

        candidate = ModelCandidate(candidate_id="classifier", provider_id="provider",
            model_id="model", context_tokens=1000, input_tokens=900,
            output_tokens=100, timeout_ms=1000)
        cache = Cache()
        client = UnderstandingHTTPClient((candidate,), {"provider": Provider()},
                                         semantic_cache=cache)
        prompt = UnderstandingPrompt(system=SYSTEM, request=request,
            response_schema=JsonObject.from_value(
                "json-schema/draft-2020-12", AdaptiveMeaning.model_json_schema()))
        with self.assertLogs("nerdush.models.providers", level="INFO") as logs:
            response = asyncio.run(client.complete_understanding(prompt))
        self.assertEqual(strict_json(response)["objective"], "Hello")
        self.assertEqual(strict_json(response)["kind"], "conversation")
        self.assertIn("LLM_CLASSIFIER_CACHE_HIT", "\n".join(logs.output))
        self.assertIn("current_user", cache.lookup_arguments["query"])

    def test_new_cache_entry_is_blindly_verified_by_independent_provider(self):
        capture = AdaptiveSpy()
        f = fixture(capture)
        asyncio.run(f.service.resolve(
            f.turn.model_copy(update={"user_text": "Hello"}), f.f.memory))
        request = capture.calls[0]
        meaning = self.meaning()
        events = []

        class Cache:
            policy = SimpleNamespace(verification_enabled=True,
                                     verification_max_pending=1)

            async def lookup(self, **kwargs):
                return SemanticCacheProbe("signature", "query", (1.0,))

            async def store(self, probe, value, **author):
                events.append("store")
                return CachedMeaning("entry", probe.signature, value,
                    author["provider_id"], author["model_id"], author["driver"], "pending")

            async def record_verification(self, entry, **result):
                events.append(("verification", result["provider_id"], result["accepted"]))

        class Provider:
            def __init__(self, name, driver):
                self.name = name
                self.connection = SimpleNamespace(driver=driver)

            def payload(self, **kwargs):
                return "/classifier", {"messages": kwargs["conversation"]}

            def measure(self, model, payload):
                return 1

            async def invoke(self, **kwargs):
                events.append(self.name)
                return meaning.model_dump(mode="json"), ModelUsage(
                    input_tokens=10, output_tokens=5)

        def candidate(name):
            return ModelCandidate(candidate_id=name, provider_id=name,
                model_id=name, context_tokens=1000, input_tokens=900,
                output_tokens=100, timeout_ms=1000)

        client = UnderstandingHTTPClient(
            (candidate("sol"), candidate("gemini")),
            {"sol": Provider("sol", "openai_responses"),
             "gemini": Provider("gemini", "google_interactions")},
            semantic_cache=Cache())
        prompt = UnderstandingPrompt(system=SYSTEM, request=request,
            response_schema=JsonObject.from_value(
                "json-schema/draft-2020-12", AdaptiveMeaning.model_json_schema()))

        async def run():
            response = await client.complete_understanding(prompt)
            await client.wait_for_comparisons()
            return response

        with self.assertLogs("nerdush.models.providers", level="INFO"):
            response = asyncio.run(run())
        self.assertEqual(response, meaning.canonical_json())
        self.assertEqual(events, ["sol", "store", "gemini",
                                  ("verification", "gemini", True)])

    def test_semantic_cache_never_replays_free_form_action_arguments(self):
        capture = AdaptiveSpy()
        f = fixture(capture)
        asyncio.run(f.service.resolve(
            f.turn.model_copy(update={"user_text": "Hello"}), f.f.memory))
        request = capture.calls[0]
        safe = AdaptiveMeaning(status="resolved", kind="action", objective="Summary",
            confidence=1.0, actions=(ActionRequest(action_id="monitoring.summary",
                arguments=JsonObject.from_value("monitoring.empty/v1", {})),),
            output=OutputPolicy(language="en"))
        unsafe = safe.model_copy(update={"actions": (ActionRequest(
            action_id="monitoring.search", arguments=JsonObject.from_value(
                "monitoring.search/v1", {"query": "customer-secret"})),)})
        self.assertTrue(UnderstandingHTTPClient._cacheable(safe, request))
        self.assertFalse(UnderstandingHTTPClient._cacheable(unsafe, request))
