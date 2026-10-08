"""Prompt metadata and structural standards have separate, explicitly loaded authority."""

from pathlib import Path

import yaml
from nerdush.agent.infrastructure_tool import register_infrastructure_tool
from nerdush.config import ToolLoggingSettings
from nerdush.infrastructure_query.declaration import (
    configure_declaration,
    default_declaration,
    load_declaration,
)
from nerdush.standards import load_standard

ROOT = Path(__file__).parents[1]


def _standard():
    """Explicit defaults represent operator configuration in isolated tests."""
    return load_standard(ROOT / "YAML/standards/interface.yml", {
        "answer": {
            "presentation": {"kind": "auto", "purpose": "overview", "delivery": "page",
                             "language": "", "include_rows": True, "show_references": False,
                             "preserve_columns": False},
            "block": {"kind": "text", "language": ""},
        }, "request": {"freshness": "auto"},
        "web_search": {"default_max_results": 5, "default_search_depth": "basic",
                       "default_topic": "general", "default_include_answer": False},
    })


def test_tool_description_and_argument_description_follow_prompt_yaml(tmp_path):
    document = yaml.safe_load((ROOT / "YAML/prompts/e0_contract.yml").read_text())
    document["tools"]["query_infrastructure"]["description"] = "Configured query description."
    document["tools"]["query_infrastructure"]["arguments"]["query"]["description"] = "Configured LQL expression."
    path = tmp_path / "prompt.yml"
    path.write_text(yaml.safe_dump(document))
    declaration = load_declaration(path, standard=_standard())
    tool = register_infrastructure_tool(
        None, tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="json", declaration=declaration, standard=declaration.standard)
    assert tool.description == "Configured query description."
    assert tool.tool_call_schema.model_json_schema()["properties"]["query"]["description"] == "Configured LQL expression."
    assert "forms" not in declaration.model_dump()


def test_forms_and_answer_schema_share_the_injected_standard():
    standard = _standard()
    declaration = load_declaration(ROOT / "YAML/prompts/e0_contract.yml", standard=standard)
    assert declaration.standard is standard
    assert declaration.forms.presentation.kinds == standard.choices("presentation_kind")
    assert declaration.forms.presentation.kinds == (
        standard.answer_model.model_json_schema()["$defs"]["Presentation"]["properties"]["kind"]["enum"])


def test_default_declaration_is_only_an_explicitly_configured_instance():
    declaration = load_declaration(ROOT / "YAML/prompts/e0_contract.yml", standard=_standard())
    configure_declaration(declaration)
    assert default_declaration() is declaration
    assert declaration.runtime_messages

