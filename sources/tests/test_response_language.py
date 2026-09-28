"""Response language is bound to the deterministically detected input language."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from langchain_core.messages import HumanMessage

from nerdush.agent.service import AgentService
from nerdush.config import ResponseLanguageSettings

_block = AgentService._response_language_block


# Set up the test scenario for service.
def _service(**overrides) -> SimpleNamespace:
    settings = ResponseLanguageSettings(**overrides)
    return SimpleNamespace(settings=SimpleNamespace(response_language=settings))


# Regression case: settings defaults cover supported languages.
def test_settings_defaults_cover_supported_languages() -> None:
    settings = ResponseLanguageSettings()

    assert settings.enabled is True
    assert set(settings.names) == {"en", "ru", "he", "es", "pt"}


# Regression case: block names the detected language.
def test_block_names_the_detected_language() -> None:
    block = _block(
        _service(),
        {"detected_language": "en", "language_confidence": 0.999996},
    )

    assert "English (en)" in block
    assert "do not govern this answer" in block
    assert "verbatim" in block


# Regression case: block is empty for unknown or low confidence language.
def test_block_is_empty_for_unknown_or_low_confidence_language() -> None:
    service = _service()

    assert _block(service, {"detected_language": "xx", "language_confidence": 1.0}) == ""
    assert _block(service, {"detected_language": "en", "language_confidence": 0.10}) == ""
    assert _block(service, {"detected_language": "en", "language_confidence": None}) == ""
    assert _block(service, {"detected_language": "", "language_confidence": 1.0}) == ""


# Regression case: block is empty for unlisted language.
def test_block_is_empty_for_unlisted_language() -> None:
    block = _block(
        _service(), {"detected_language": "de", "language_confidence": 1.0}
    )

    assert block == ""


# Regression case: block is empty when disabled.
def test_block_is_empty_when_disabled() -> None:
    block = _block(
        _service(enabled=False),
        {"detected_language": "ru", "language_confidence": 1.0},
    )

    assert block == ""


# Regression case: host literal inherits previous natural language.
def test_host_literal_inherits_previous_natural_language() -> None:
    class Router:
        # Set up the test scenario for detect language.
        @staticmethod
        def detect_language(text: str) -> tuple[str, float]:
            if text == "node2":
                return "pt", 0.99
            return "en", 0.98

    service = AgentService.__new__(AgentService)
    service.nlp_router = Router()
    state = {
        "request_id": "request-1",
        "user_text": "node2",
        "routing_text": "node2",
        "request_fingerprint": "",
        "messages": [
            HumanMessage(content="What operating system does this host run?"),
            HumanMessage(content="node2"),
        ],
    }

    result = asyncio.run(service._detect_language_node(state))

    assert result == {"detected_language": "en", "language_confidence": 0.98}
