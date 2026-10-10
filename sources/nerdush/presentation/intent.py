"""Apply YAML presentation preferences to the current request without a model call."""

from __future__ import annotations

import re

from nerdush.presentation.delivery import DeliveryPolicy


def request_matches(text: str, patterns: list[str]) -> bool:
    """Recognize a configured presentation instruction, independently of entity names."""
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def authorize_delivery(text: str, formats, delivery_policy: DeliveryPolicy) -> str:
    """Apply configured delivery defaults to an explicitly requested selection."""
    policy = formats.table_rendering
    if request_matches(text, policy.full_delivery_patterns):
        return "all"
    if request_matches(text, [*policy.preserve_columns_patterns, *policy.require_rows_patterns]):
        return delivery_policy.default_table_delivery
    return "page"
