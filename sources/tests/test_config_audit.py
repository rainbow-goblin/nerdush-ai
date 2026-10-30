"""Configuration drift gate.

The settings models inherit pydantic's default ``extra="ignore"``, so a stale or
misspelled key in config.yml is discarded at load time and behaves exactly like a
correct one. This gate makes that class of drift fail in CI instead.
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

SOURCES = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCES / "scripts"))

from audit_config import _walk, declared_paths, runtime_references, runtime_sources  # noqa: E402

from nerdush.config import Settings  # noqa: E402


# Set up the test scenario for audit.
def _audit() -> tuple[list[str], list[str]]:
    data = yaml.safe_load((SOURCES / "config.yml").read_text()) or {}
    orphans: list[str] = []
    defaults: list[str] = []
    _walk(data, Settings, "", orphans, defaults)
    return orphans, defaults


# Regression case: config has no orphan keys.
def test_config_has_no_orphan_keys() -> None:
    orphans, _ = _audit()

    assert orphans == [], f"config.yml keys no model declares: {orphans}"


def test_audit_descends_into_named_catalogs() -> None:
    """llm.models is a map of user-chosen ids, not a fixed field set.

    A catalog entry with an undeclared field must still be reported, otherwise
    the gate would pass by simply skipping the largest section of the file.
    """

    data = {"llm": {"models": {"some_model": {"not_a_declared_field": 1}}}}
    orphans: list[str] = []
    _walk(data, Settings, "", orphans, [])

    assert orphans == ["llm.models.some_model.not_a_declared_field"]


def test_runtime_audit_excludes_tests_comments_and_unreachable_modules(tmp_path):
    """A legacy test or module must not hide an unused configuration candidate."""
    (tmp_path / "nerdush").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "bot.py").write_text("from nerdush.current import start\n")
    (tmp_path / "nerdush/__init__.py").write_text("")
    (tmp_path / "nerdush/current.py").write_text(
        "def start(settings):\n    # settings.ignored_comment\n    return settings.live_value\n"
    )
    (tmp_path / "nerdush/retired.py").write_text("value = settings.retired_value\n")
    (tmp_path / "tests/test_legacy.py").write_text("value = settings.test_only_value\n")
    modules, reached = runtime_sources(tmp_path)
    assert "nerdush.retired" not in reached
    assert "tests.test_legacy" not in modules
    refs = runtime_references([modules[name] for name in reached])
    assert "live_value" in refs
    assert not refs.intersection({"ignored_comment", "retired_value", "test_only_value"})


def test_runtime_audit_preserves_dynamic_adapters_and_standalone_cli(tmp_path):
    """Configured adapters and explicit CLI entry points remain maintained roots."""
    (tmp_path / "YAML").mkdir()
    (tmp_path / "nerdush").mkdir()
    (tmp_path / "bot.py").write_text("import nerdush\n")
    (tmp_path / "nerdush/__init__.py").write_text("")
    (tmp_path / "nerdush/adapter.py").write_text("class Adapter: pass\n")
    (tmp_path / "nerdush/command.py").write_text("if __name__ == '__main__':\n    print('ready')\n")
    (tmp_path / "YAML/enrichment.yml").write_text("adapter: nerdush.adapter:Adapter\n")
    _, reached = runtime_sources(tmp_path)
    assert {"nerdush.adapter", "nerdush.command"} <= reached


def test_config_audit_keeps_distinct_field_ownership_paths():
    """Repeated leaf names remain separate review items rather than merged names."""
    paths = declared_paths(Settings)
    assert "agent.livestatus_query.enabled" in paths
    assert "agent.persistence.enabled" in paths
