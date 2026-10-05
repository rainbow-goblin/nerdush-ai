import json
from pathlib import Path

import pytest
import yaml
from nerdush.config import load_settings
from nerdush.prompts import compose_prompt_files, load_prompt_file, render_prompt


# Regression case: render prompt builds markdown sections.
def test_render_prompt_builds_markdown_sections() -> None:
    rendered = render_prompt(
        {
            "title": "Combined",
            "sections": [
                {"heading": "Rules", "bullets": ["One", "Two"]},
            ],
        }
    )
    assert rendered.startswith("# Combined")
    assert "## Rules" in rendered
    assert "- One" in rendered


# Regression case: prompt yaml has prompt root.
def test_prompt_yaml_has_prompt_root() -> None:
    root = Path(__file__).parents[1]
    payload = yaml.safe_load((root / "prompts" / "base.yml").read_text(encoding="utf-8"))
    assert isinstance(payload["prompt"], dict)


# Regression case: fireworks reasoning is explicit not inferred.
def test_fireworks_reasoning_is_explicit_not_inferred(monkeypatch) -> None:
    # DeepSeek V4 promotes "low" to "high", so the non-thinking profile uses
    # explicit provider-native switches while the deep-analysis profile asks
    # for "high" directly.
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    root = Path(__file__).parents[1]
    settings = load_settings(root / "config.yml")
    deepseek_flash = settings.llm.models["fireworks_deepseek-v4p1-flash"].options
    deepseek_pro = settings.llm.models["fireworks_deepseek_v4_pro_0813"].options

    assert deepseek_flash["extra_body"] == {
        "reasoning_effort": "none",
        "chat_template_kwargs": {"enable_thinking": False},
    }
    assert deepseek_flash["timeout"] == 120
    assert deepseek_pro["extra_body"] == {"reasoning_effort": "high"}
    assert deepseek_pro["timeout"] == 360

def test_execution_and_routing_use_distinct_layered_contracts(monkeypatch):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    root = Path(__file__).parents[1]
    settings = load_settings(root / "config.yml")
    prompt = settings.llm.defaults.system_prompt
    assert prompt.startswith("# Nerdush AI — identity and behaviour")
    assert "from query_topology2 and query_monitoring_problems" in prompt
    resolved = settings.agent.persona.resolve({}, {})
    composed = settings.agent.persona.execution_prompt(prompt, resolved)
    assert composed.index("# Nerdush E0 — usual") < composed.index("# Nerdush role") < composed.index("# Nerdush style") < composed.index("# Nerdush answer contract")
    assert "ROUTING ONLY" not in prompt
    routing = settings.llm.defaults.routing_prompt
    assert routing.startswith("# Nerdush AI — identity and behaviour")
    assert "ROUTING ONLY" in routing
    assert "# Nerdush E0" not in routing
    assert "# Nerdush answer contract" not in routing
    assert "COMPLETE TOPOLOGY2 FIELD CATALOGUE" not in routing


@pytest.mark.parametrize("name", ["e0", "e1", "e2"])
def test_profiles_share_one_valid_multilingual_answer_contract(name):
    from nerdush.agent.presentation import AnswerDraft

    root = Path(__file__).parents[1] / "prompts"
    text = compose_prompt_files([f"{name}.yml", "answer.yml"], relative_to=root)
    assert text.count("# Nerdush answer contract") == 1
    contract = yaml.safe_load((root / "answer.yml").read_text())["prompt"]
    section = next(part for part in contract["sections"] if "code" in part)
    examples = json.loads(section["code"])
    assert len(examples) == 5
    for example in examples:
        AnswerDraft.model_validate(example)


def test_understand_examples_preserve_five_languages_and_routing_fields():
    from nerdush.agent.intent import RequestUnderstanding

    root = Path(__file__).parents[1] / "prompts"
    spec = yaml.safe_load((root / "understand.yml").read_text())["prompt"]
    examples = json.loads(next(part["code"] for part in spec["sections"] if "code" in part))
    assert {example["language"] for example in examples} == {"en", "ru", "he", "es", "pt"}
    interpretations = [RequestUnderstanding.model_validate(item["interpretation"]) for item in examples]
    assert {item.conversation_level for item in interpretations} == {"E0", "E1", "E2"}
    assert interpretations[1].conversation_level == "E0"
    assert interpretations[1].communication["likely_tone"] == "frustrated"
    assert interpretations[2].communication["language"] == "en"


def test_prompt_includes_report_cycles(tmp_path):
    path = tmp_path / "loop.yml"
    path.write_text("includes: [loop.yml]\nprompt: {title: Loop, intro: Test}\n")
    with pytest.raises(ValueError, match="Cyclic prompt include"):
        load_prompt_file(path)


def test_layer_composition_is_stable_and_rejects_scalar_path_lists():
    root = Path(__file__).parents[1]
    paths = ["prompts/base.yml", "prompts/e0.yml"]
    assert compose_prompt_files(paths, relative_to=root) == compose_prompt_files(paths, relative_to=root)
    with pytest.raises(ValueError, match="list of nonempty file paths"):
        compose_prompt_files("prompts/base.yml", relative_to=root)

