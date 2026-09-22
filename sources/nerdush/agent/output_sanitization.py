"""Lossless cleanup of model output before it reaches runtime consumers."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from langchain_core.messages import AIMessage


_REASONING_BLOCK_RE = re.compile(
    r"<\s*(think|thinking|reasoning)\b[^>]*>.*?<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_UNCLOSED_REASONING_RE = re.compile(
    r"<\s*(?:think|thinking|reasoning)\b[^>]*>.*\Z",
    re.IGNORECASE | re.DOTALL,
)
_ORPHAN_REASONING_END_RE = re.compile(
    r"\A.*?<\s*/\s*(?:think|thinking|reasoning)\s*>",
    re.IGNORECASE | re.DOTALL,
)
_REASONING_TAG_RE = re.compile(
    r"<\s*/?\s*(?:think|thinking|reasoning)\b[^>]*>",
    re.IGNORECASE,
)
_REASONING_LABEL_RE = re.compile(
    r"(?im)^\s*(?:here(?:'|’)s\s+(?:a|my|the)\s+thinking\s+process|"
    r"(?:my\s+)?thinking\s+process|hidden\s+reasoning)\s*:\s*$\n?"
)


def sanitize_model_output(text: str) -> str:
    """Remove hidden reasoning blocks while preserving the final answer.

    This function does not judge answer quality, language, evidence coverage,
    or policy. It never requests another model and never rejects an answer.
    """

    value = str(text)
    value = _REASONING_BLOCK_RE.sub("", value)
    value = _UNCLOSED_REASONING_RE.sub("", value)
    value = _ORPHAN_REASONING_END_RE.sub("", value)
    value = _REASONING_TAG_RE.sub("", value)
    value = _REASONING_LABEL_RE.sub("", value)
    return value.strip()


def sanitize_ai_message(message: AIMessage) -> AIMessage:
    """Return the same model message with only hidden reasoning removed."""

    original = str(message.text)
    sanitized = sanitize_model_output(original)
    if sanitized == original:
        return message
    return message.model_copy(update={"content": sanitized})


def sanitize_model_response(response: Any) -> Any:
    """Sanitize every AI message in a LangChain ``ModelResponse``-like value."""

    result = getattr(response, "result", None)
    if not isinstance(result, list):
        return response
    sanitized = [
        sanitize_ai_message(message) if isinstance(message, AIMessage) else message
        for message in result
    ]
    return replace(response, result=sanitized)
