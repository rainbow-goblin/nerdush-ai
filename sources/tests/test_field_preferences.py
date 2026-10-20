"""Sparse operator preferences reach the model without changing query access."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import yaml

from nerdush.persona import PersonaSettings, load_persona_settings
from nerdush.prompts import compose_prompt_files, load_prompt_file, render_field_preferences


ROOT = Path(__file__).parents[1]
CATALOG = ROOT / "YAML/presentation/field-preferences.yml"


class FieldPreferenceTests(unittest.TestCase):
    """Exercise partial reviews, deployment composition and prompt identity."""

    def test_unreviewed_attributes_and_fields_stay_unset(self):
        """An annotation does not invent importance, order or parent defaults."""
        review = {
            "Host.hardware": {"display": "on_request", "importance": None},
            "Host.name": {"priority": 2, "comment": "Keep the owner visible"},
            "Port.mtu": {"display": "", "priority": None},
        }
        original = deepcopy(review)
        text = render_field_preferences(review)
        self.assertEqual(review, original)
        self.assertIn('"display": "on_request"', text)
        self.assertIn('"priority": 2', text)
        self.assertNotIn('"importance"', text)
        self.assertNotIn("Port.mtu", text)
        self.assertNotIn("Server.model", text)
        self.assertEqual(render_field_preferences({}), "")

    def test_invalid_annotation_shapes_fail_before_model_use(self):
        """Catch malformed configuration rather than silently dropping choices."""
        cases = [[], {"Host": {}}, {"Host.name": []},
                 {"Host.name": {"hidden": True}},
                 {"Host.name": {"display": False}},
                 {"Host.name": {"priority": True}},
                 {"Host.name": {"priority": 0}},
                 {"Host.name": {"priority": 1.5}}]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                render_field_preferences(value)

    def test_reviewed_ids_exist_without_removing_unreviewed_schema(self):
        """Preference IDs refer to declared fields, aliases or collection keys."""
        schema = yaml.safe_load((ROOT / "YAML/schema.yml").read_text())
        before = deepcopy(schema)
        review = yaml.safe_load(CATALOG.read_text())["field_preferences"]
        for field_id in review:
            kind, field = field_id.split(".")
            self.assertIn(kind, schema["kinds"])
            fields = schema["kinds"][kind]["fields"]
            aliases = schema.get("query_aliases", {}).get(kind, {})
            self.assertTrue(field == "key" or field in fields or field in aliases, field_id)
        render_field_preferences(review)
        self.assertEqual(schema, before)
        unreviewed = next((
            f"{kind}.{field}"
            for kind, declaration in schema["kinds"].items()
            for field in declaration["fields"]
            if f"{kind}.{field}" not in review
        ), None)
        if unreviewed is not None:
            self.assertNotIn(f"`{unreviewed}`", render_field_preferences(review))

    def test_all_execution_profiles_receive_one_reviewed_catalog(self):
        """Shared answer inclusion carries every annotation into every level."""
        review = yaml.safe_load(CATALOG.read_text())["field_preferences"]
        for level in ("e0", "e1", "e2"):
            with self.subTest(level=level):
                text = compose_prompt_files(
                    [f"{level}.yml", "answer.yml"],
                    relative_to=ROOT / "YAML/prompts",
                )
                self.assertEqual(text.count("# Operator field display preferences"), 1)
                for field_id in review:
                    self.assertEqual(text.count(f"`{field_id}`"), 1, field_id)

    def test_prompt_trace_matches_bytes_and_changes_with_annotations(self):
        """Logging and existing prompt-cache keys see actual reviewed content."""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "answer.yml").write_text("prompt: Answer standard\nincludes: [review.yml]\n")
            review_path = root / "review.yml"
            def load(mode):
                """Reload one operator edit through the normal persona loader."""
                review_path.write_text(yaml.safe_dump({
                    "prompt": "Operator guidance",
                    "field_preferences": {"Host.name": {"display": mode}},
                }))
                spec = load_persona_settings(
                    {"enabled": False, "answer_file": "answer.yml"}, relative_to=root,
                )
                return PersonaSettings.model_validate(spec)
            first = load("overview")
            resolved = {"role": "auto", "style": "auto"}
            self.assertEqual(
                first.execution_prompt("", resolved),
                "\n\n".join(c["content"] for c in first.execution_components(resolved)),
            )
            second = load("diagnostics")
            self.assertNotEqual(first.answer_prompt, second.answer_prompt)
            self.assertNotEqual(
                first.answer_components[-1]["sha256"],
                second.answer_components[-1]["sha256"],
            )
            self.assertNotEqual(
                first.answer_components[-1]["source_sha256"],
                second.answer_components[-1]["source_sha256"],
            )

    def test_explicit_alias_annotations_are_preserved_independently(self):
        """Do not silently resolve the operator's differing alias annotations."""
        review = {
            "SemanticHost.canonical_os": {"display": "on_request"},
            "SemanticHost.normalized_os": {"display": "overview"},
        }
        text = render_field_preferences(review)
        lines = text.splitlines()
        self.assertTrue(any('"on_request"' in line and "`SemanticHost.canonical_os`" in line for line in lines))
        self.assertTrue(any('"overview"' in line and "`SemanticHost.normalized_os`" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
