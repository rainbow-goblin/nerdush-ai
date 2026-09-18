import asyncio
import json
import unittest

from nerdush.contracts.base import canonical_json
from nerdush.contracts.policy import OutputPolicy
from nerdush.contracts.understanding import AdaptiveMeaning, UnderstandingPrompt
from nerdush.models.understanding import StructuredUnderstanding
from tests.understanding.fixtures import fixture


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
