from pathlib import Path

import yaml
from nerdush.config import load_settings
from nerdush.prompts import render_prompt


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


# Regression case: combined prompt is single yaml source.


# Regression case: prompt yaml has prompt root.
def test_prompt_yaml_has_prompt_root() -> None:
    root = Path(__file__).parents[1]
    payload = yaml.safe_load((root / "prompts" / "default.yml").read_text(encoding="utf-8"))
    assert isinstance(payload["prompt"], dict)


# Regression case: combined prompt requires compact default response formats.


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

def test_e0_prompt_is_the_configured_behavioral_source(monkeypatch):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    root = Path(__file__).parents[1]
    settings = load_settings(root / "config.yml")
    prompt = settings.llm.defaults.system_prompt
    assert prompt.startswith("# Nerdush E0")
    assert "exclusively from query_topology2" in prompt
    assert "separate presentation node" in prompt
    assert "without your context" not in prompt
    assert "reviewed unread pages" in prompt
    assert "E1 and E2 are future declarations" in prompt
