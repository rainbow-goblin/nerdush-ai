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

from audit_config import _walk  # noqa: E402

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
