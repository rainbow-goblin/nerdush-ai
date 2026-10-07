"""Apply YAML presentation preferences to the current request without a model call."""

from __future__ import annotations

import re


def request_matches(text: str, patterns: list[str]) -> bool:
    """Recognize a configured presentation instruction, independently of entity names."""
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def authorize_delivery(text: str, formats) -> str:
    """Full delivery requires an explicit instruction in the original user message."""
    return "all" if request_matches(
        text, formats.table_rendering.full_delivery_patterns) else "page"
