import json
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any, get_args, get_origin
import unittest

from pydantic import ValidationError
from nerdush.contracts.base import FrozenValue, JsonObject
from nerdush.contracts.codec import CONTRACT_TYPES, decode, encode, schema_document, schema_fingerprints
from nerdush.contracts.identity import Scope
from tests.contracts.fixtures import fixture, payload, roots


class SerializationTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()

    def test_all_registered_types_have_round_trip_fixtures(self):
        values = roots(self.f)
        self.assertEqual({type(v) for v in values}, set(CONTRACT_TYPES))
        for value in values:
            with self.subTest(contract=type(value).__name__):
                restored = decode(encode(value))
                self.assertEqual(type(restored), type(value))
                self.assertEqual(restored, value)
                self.assertEqual(restored.fingerprint(), value.fingerprint())
                self.assertEqual(encode(restored), encode(value))

    def test_all_contracts_reject_unknown_fields(self):
        for value in roots(self.f):
            with self.subTest(contract=type(value).__name__):
                data = value.model_dump(mode="json")
                data["surprise"] = "must not pass"
                with self.assertRaises(ValidationError):
                    decode(json.dumps(data))

    def test_all_contracts_are_frozen(self):
        for value in roots(self.f):
            with self.subTest(contract=type(value).__name__):
                with self.assertRaises(ValidationError):
                    value.schema_id = value.schema_id

    def test_nested_model_is_frozen(self):
        with self.assertRaises(ValidationError):
            self.f.plan.targets[0].canonical_name = "changed"

    def test_no_mutable_or_any_fields_in_contract_graph(self):
        visited = set()
        def visit(annotation):
            self.assertIsNot(annotation, Any)
            self.assertNotIn(get_origin(annotation) or annotation, (dict, list, set, bytearray))
            if isinstance(annotation, type) and issubclass(annotation, FrozenValue):
                if annotation in visited:
                    return
                visited.add(annotation)
                for field in annotation.model_fields.values():
                    visit(field.annotation)
            else:
                for item in get_args(annotation):
                    visit(item)
        for kind in CONTRACT_TYPES:
            visit(kind)
        self.assertGreater(len(visited), len(CONTRACT_TYPES))

    def test_extension_input_and_unpacked_value_are_detached(self):
        original = {"nested": [1, {"host": "A"}]}
        value = payload(original)
        original["nested"][1]["host"] = "B"
        unpacked = value.unpack()
        unpacked["nested"].append("changed")
        self.assertEqual(value.unpack(), {"nested": [1, {"host": "A"}]})

    def test_extension_json_key_order_is_canonical(self):
        self.assertEqual(payload({"b": 2, "a": 1}).fingerprint(), payload({"a": 1, "b": 2}).fingerprint())

    def test_invalid_extension_values_are_rejected(self):
        for value in ({1: "non-string key"}, {"tuple": (1, 2)}, {"set": {1}}, {"nan": float("nan")}):
            with self.subTest(value=repr(value)), self.assertRaises(ValueError):
                payload(value)

    def test_extension_requires_json_object(self):
        for text in ("[]", "null", '"text"', '{"a":1,"a":2}', '{"a":NaN}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                JsonObject(schema_ref="test/v1", encoded=text)

    def test_duplicate_keys_rejected_on_wire(self):
        text = encode(self.f.turn)
        with self.assertRaises(ValueError):
            decode(text[:-1] + ',"turn_id":"replacement"}')

    def test_nan_and_infinity_rejected_on_wire(self):
        for value in ("NaN", "Infinity", "-Infinity", "1e10000"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                decode(encode(self.f.turn).replace('"language_confidence":1.0', '"language_confidence":' + value))

    def test_schema_version_is_mandatory_on_wire(self):
        data = self.f.turn.model_dump(mode="json")
        del data["schema_id"]
        with self.assertRaises(ValueError):
            decode(json.dumps(data))

    def test_unknown_schema_version_is_rejected(self):
        with self.assertRaises(ValueError):
            decode(encode(self.f.turn).replace("nerdush.turn-input/v1", "nerdush.turn-input/v999"))

    def test_non_object_wire_rejected(self):
        with self.assertRaises(ValueError):
            decode("[]")

    def test_unregistered_values_cannot_cross_wire(self):
        with self.assertRaises(ValueError):
            encode(self.f.scope)

    def test_unregistered_schema_rejected(self):
        with self.assertRaises(ValueError):
            schema_document(Scope)

    def test_model_copy_revalidates_fields_and_unknown_keys(self):
        for update in ({"extra": 1}, {"language_confidence": "1"}, {"user_text": "  "}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                self.f.turn.model_copy(update=update)

    def test_model_copy_deep_preserves_valid_value(self):
        self.assertEqual(self.f.plan.model_copy(deep=True), self.f.plan)

    def test_model_construct_is_forbidden(self):
        with self.assertRaises(TypeError):
            type(self.f.turn).model_construct(turn_id="fake")

    def test_integer_fields_reject_bool_and_numeric_strings(self):
        for value in (True, "2", 2.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.f.plan.limits.model_copy(update={"max_concurrency": value})

    def test_wire_integer_fields_reject_bool_and_numeric_strings(self):
        for value in (True, "300", 2.5):
            data = self.f.prompt.model_dump(mode="json")
            data["estimated_input_tokens"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                decode(json.dumps(data))

    def test_naive_timestamps_rejected(self):
        with self.assertRaises(ValueError):
            self.f.turn.model_copy(update={"received_at": self.f.turn.received_at.replace(tzinfo=None)})

    def test_equivalent_timezone_instants_have_same_fingerprint(self):
        shifted = self.f.turn.received_at.astimezone(timezone(timedelta(hours=3)))
        self.assertEqual(self.f.turn.fingerprint(), self.f.turn.model_copy(update={"received_at": shifted}).fingerprint())

    def test_user_text_is_not_silently_trimmed(self):
        turn = self.f.turn.model_copy(update={"user_text": "  exact user text\n"})
        self.assertEqual(decode(encode(turn)).user_text, "  exact user text\n")

    def test_schema_fingerprint_snapshot(self):
        path = Path(__file__).resolve().parents[2] / "schemas/v2/contract-fingerprints.json"
        self.assertEqual(schema_fingerprints(), json.loads(path.read_text(encoding="utf-8")))

    def test_schemas_are_closed_and_versioned(self):
        for kind in CONTRACT_TYPES:
            with self.subTest(contract=kind.__name__):
                schema = schema_document(kind)
                self.assertFalse(schema["additionalProperties"])
                self.assertEqual(schema["properties"]["schema_id"]["const"], schema["$id"])
                for child in schema.get("$defs", {}).values():
                    if child.get("type") == "object":
                        self.assertFalse(child["additionalProperties"])
