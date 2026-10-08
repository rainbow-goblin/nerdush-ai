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
    payload = yaml.safe_load((root / "YAML/prompts" / "base.yml").read_text(encoding="utf-8"))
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


@pytest.mark.parametrize("name", ["e0", "e1", "e2"])
def test_profiles_share_one_valid_multilingual_answer_contract(name):
    root = Path(__file__).parents[1] / "YAML/prompts"
    text = compose_prompt_files([f"{name}.yml", "answer.yml"], relative_to=root)
    assert text.count("# Nerdush answer contract") == 1
    rendered = load_prompt_file(root / "answer.yml")
    assert "Do not wrap those answers in JSON" in rendered
    assert "result_ref" in rendered and "supplied infrastructure and web tools" in rendered


def test_prompt_includes_report_cycles(tmp_path):
    path = tmp_path / "loop.yml"
    path.write_text("includes: [loop.yml]\nprompt: {title: Loop, intro: Test}\n")
    with pytest.raises(ValueError, match="Cyclic prompt include"):
        load_prompt_file(path)


def test_layer_composition_is_stable_and_rejects_scalar_path_lists():
    root = Path(__file__).parents[1]
    paths = ["YAML/prompts/base.yml", "YAML/prompts/e0.yml"]
    assert compose_prompt_files(paths, relative_to=root) == compose_prompt_files(paths, relative_to=root)
    with pytest.raises(ValueError, match="list of nonempty file paths"):
        compose_prompt_files("YAML/prompts/base.yml", relative_to=root)


def test_loaded_executor_has_integrated_understanding_before_execution(monkeypatch):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    root = Path(__file__).parents[1]
    settings = load_settings(root / "config.yml")
    for level in ("E0", "E1", "E2"):
        prompt = settings.llm.defaults.execution_levels[level].system_prompt
        assert prompt.index("Understand before acting or answering") < prompt.index(f"# Nerdush {level}")
        assert "ROUTING ONLY" not in prompt
        assert "recommended_conversation_level" not in prompt
        assert "Do not emit a separate classification" in prompt
        assert "continuation that depends on prior dialogue" in prompt
        for language in ("EN", "RU", "HE", "ES", "PT"):
            assert f"{language}:" in prompt
    assert not hasattr(settings.llm.defaults, "routing_prompt")
