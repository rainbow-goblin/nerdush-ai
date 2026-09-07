"""Response language is bound to the deterministically detected input language."""

from __future__ import annotations

from types import SimpleNamespace

from nerdush.agent.service import AgentService
from nerdush.config import ResponseLanguageSettings

_block = AgentService._response_language_block


def _service(**overrides) -> SimpleNamespace:
    settings = ResponseLanguageSettings(**overrides)
    return SimpleNamespace(settings=SimpleNamespace(response_language=settings))


def test_settings_defaults_cover_supported_languages() -> None:
    settings = ResponseLanguageSettings()

    assert settings.enabled is True
    assert set(settings.names) == {"en", "ru", "he", "es", "pt"}


def test_block_names_the_detected_language() -> None:
    block = _block(
        _service(),
        {"detected_language": "en", "language_confidence": 0.999996},
    )

    assert "English (en)" in block
    assert "do not govern this answer" in block
    assert "verbatim" in block


def test_block_is_empty_for_unknown_or_low_confidence_language() -> None:
    service = _service()

    assert _block(service, {"detected_language": "xx", "language_confidence": 1.0}) == ""
    assert _block(service, {"detected_language": "en", "language_confidence": 0.10}) == ""
    assert _block(service, {"detected_language": "en", "language_confidence": None}) == ""
    assert _block(service, {"detected_language": "", "language_confidence": 1.0}) == ""


def test_block_is_empty_for_unlisted_language() -> None:
    block = _block(
        _service(), {"detected_language": "de", "language_confidence": 1.0}
    )

    assert block == ""


def test_block_is_empty_when_disabled() -> None:
    block = _block(
        _service(enabled=False),
        {"detected_language": "ru", "language_confidence": 1.0},
    )

    assert block == ""
