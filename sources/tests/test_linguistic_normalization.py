"""Format-control normalization applied before linguistic analysis."""

from __future__ import annotations

from nerdush.routing.linguistic_backend import normalize_hebrew, strip_format_controls


# Regression case: telegram rtl bidi isolates are removed.
def test_telegram_rtl_bidi_isolates_are_removed() -> None:
    raw = "\u200e\u2068Show me the status of intkvm1\u2069"

    assert strip_format_controls(raw) == "Show me the status of intkvm1"


# Regression case: orthographic joiners are retained.
def test_orthographic_joiners_are_retained() -> None:
    raw = "\u200cabc\u200d"

    assert strip_format_controls(raw) == raw


# Regression case: ordinary text is unchanged.
def test_ordinary_text_is_unchanged() -> None:
    for text in ("Show me pf01", "Покажи хосты", "מה מצב עם ניטור?"):
        assert strip_format_controls(text) == text


# Regression case: hebrew normalization composes with control stripping.
def test_hebrew_normalization_composes_with_control_stripping() -> None:
    raw = "\u2068מה\u05b8 מצב\u2069"

    assert normalize_hebrew(strip_format_controls(raw)) == "מה מצב"
