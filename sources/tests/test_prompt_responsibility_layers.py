"""Prompt composition keeps prose separate from data declarations and user state."""

from pathlib import Path

import yaml

from nerdush.persona import PersonaSettings, load_persona_settings
from nerdush.prompts import compose_prompt_files, load_prompt_file

ROOT = Path(__file__).parents[1]


def test_loader_does_not_implicitly_inject_declarations(tmp_path):
    path = tmp_path / "interface.yml"
    path.write_text(yaml.safe_dump({
        "prompt": {"title": "Instructions", "intro": "Choose the required data."},
        "forms": {"presentation": {"kinds": ["unsupported-surprise"]}},
        "tools": {"secret": {"description": "unused-tool-text"}},
        "runtime_messages": {"repair": "only-on-runtime-repair"},
    }), encoding="utf-8")
    rendered = load_prompt_file(path)
    assert "Choose the required data." in rendered
    assert "unsupported-surprise" not in rendered
    assert "unused-tool-text" not in rendered
    assert "only-on-runtime-repair" not in rendered


def test_persona_execution_guidance_is_loaded_from_catalog(tmp_path):
    (tmp_path / "answer.yml").write_text("prompt: 'Shared answer standard'\n", encoding="utf-8")
    (tmp_path / "role.yml").write_text("prompt: 'Configured execution profile'\n", encoding="utf-8")
    catalog = {
        "prompt": "Operator-owned persona guidance.",
        "roles": {"conversation": {
            "labels": {"en": "Conversation"}, "description": "Talk", "file": "role.yml"}},
    }
    styles = {"styles": {"neutral": {
        "labels": {"en": "Neutral"}, "description": "Plain", "prompt": "Configured tone"}}}
    (tmp_path / "catalog.yml").write_text(yaml.safe_dump(catalog), encoding="utf-8")
    (tmp_path / "styles.yml").write_text(yaml.safe_dump(styles), encoding="utf-8")
    spec = {"enabled": True, "catalog_file": "catalog.yml", "styles_file": "styles.yml",
            "answer_file": "answer.yml", "default_role": "conversation", "default_style": "neutral"}
    settings = PersonaSettings.model_validate(load_persona_settings(spec, relative_to=tmp_path))
    prompt = settings.execution_prompt("Base", {"role": "conversation", "style": "neutral"})
    assert "Operator-owned persona guidance." in prompt
    assert "Choose the task approach and tone inside this execution call" not in prompt
    assert prompt.index("Base") < prompt.index("Operator-owned") < prompt.index("Shared answer")
    first_hash = settings.catalog_hash
    catalog["prompt"] = "Changed operator-owned persona guidance."
    (tmp_path / "catalog.yml").write_text(yaml.safe_dump(catalog), encoding="utf-8")
    changed = load_persona_settings(spec, relative_to=tmp_path)
    assert changed["catalog_hash"] != first_hash


def test_shared_prompt_layers_have_one_answer_rule_and_no_legacy_tool_names():
    prompt = compose_prompt_files([
        "YAML/prompts/base.yml", "YAML/prompts/interpret.yml", "YAML/prompts/e0.yml",
        "YAML/prompts/e0_contract.yml", "YAML/prompts/answer.yml",
    ], relative_to=ROOT)
    assert prompt.count("Return AnswerDraft JSON for every final answer") == 1
    assert "query_topology" not in prompt
    assert "query_livestatus" not in prompt
    assert "query_monitoring_problems" not in prompt
    assert "presentation.query" not in prompt
    assert "execution_status, coverage, freshness and preview independently" in prompt
    assert "The runtime owns budgets" in prompt
    assert "The tool owns identity resolution" in prompt

