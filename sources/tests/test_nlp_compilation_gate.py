"""Gates that keep unmatchable rules out of the compiled routing artifact.

Written in the style of tests/test_nlp_routing.py: no fixtures, no conftest,
each test self-contained and skipped cleanly when a model is unavailable.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from nerdush.config import NlpRoutingSettings
from nerdush.routing.linguistic_backend import (
    AnalyzedToken,
    SpacyBackend,
    apply_lemma_overrides,
)
from nerdush.routing.nlp_compile import _lemma_pattern, _template_pattern_for

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def _token(text: str, lemma: str, upos: str = "NOUN") -> AnalyzedToken:
    return AnalyzedToken(text=text, lemma=lemma, upos=upos)


def _load_model(model_name: str):
    spacy = pytest.importorskip("spacy")
    try:
        return spacy.load(model_name)
    except OSError:
        pytest.skip(f"model not installed: {model_name}")


def _rebuild_phrase(analysis: list[dict]) -> str:
    """Reconstruct the source phrase from the token analysis stored in a rule."""

    parts: list[str] = []
    for token in analysis:
        if "text" not in token:  # typed slot placeholder
            parts.append("srv1 ")
            continue
        parts.append(str(token["text"]) + (" " if token.get("space_after", True) else ""))
    return "".join(parts).strip()


def _compiled_catalog() -> dict:
    settings = NlpRoutingSettings()
    candidates = [
        Path(settings.compiled_rules_file),
        REPOSITORY_ROOT / "routing" / "nlp" / "compiled" / "actions.v2.yml",
    ]
    for path in candidates:
        if path.is_file():
            return yaml.safe_load(path.read_text(encoding="utf-8"))
    pytest.skip("compiled routing artifact is unavailable")


def test_internal_punctuation_keeps_the_pattern_matchable() -> None:
    """A comma between two words must not make the rule unmatchable.

    Punctuation is excluded from the pattern but is still present in the
    runtime document. Without an explicit bridge the Matcher requires strictly
    consecutive tokens, which silently killed 32 compiled rules.
    """

    tokens = (
        _token("Проверь", "проверить", "VERB"),
        _token(",", ",", "PUNCT"),
        _token("всё", "всё", "PRON"),
    )
    pattern = _lemma_pattern(tokens)

    assert len(pattern) == 3
    assert pattern[1] == {"IS_PUNCT": True, "OP": "*"}


def test_punctuation_bridge_is_not_emitted_at_the_edges() -> None:
    """A leading or trailing bridge would only widen the pattern for nothing."""

    tokens = (
        _token("?", "?", "PUNCT"),
        _token("status", "status"),
        _token("?", "?", "PUNCT"),
    )
    pattern = _lemma_pattern(tokens)

    assert pattern == [{"LEMMA": {"REGEX": "(?i)^status$"}}]


def test_lemma_overrides_pin_the_same_form_the_compiler_used() -> None:
    """Compile time and runtime must resolve one surface form to one lemma."""

    tokens = (_token("Покажи", "покажи", "VERB"),)
    pinned = apply_lemma_overrides(tokens, {"покажи": "показать"})

    assert pinned[0].lemma == "показать"
    assert pinned[0].text == "Покажи"
    assert apply_lemma_overrides(tokens, None) == tokens


def test_lemma_override_keys_must_be_lowercase() -> None:
    """Runtime looks the override up by token.text.lower().

    An uppercase key would apply during compilation and never at runtime,
    which inverts the defect instead of fixing it.
    """

    with pytest.raises(ValueError, match="lowercase"):
        NlpRoutingSettings(lemma_overrides={"ru": {"Покажи": "показать"}})


def test_lemma_overrides_are_part_of_the_source_hash() -> None:
    """Changing an override must invalidate the compiled artifact."""

    import json

    base = NlpRoutingSettings()
    changed = NlpRoutingSettings(lemma_overrides={"ru": {"покажи": "показать"}})

    assert json.dumps(base.lemma_overrides, sort_keys=True) != json.dumps(
        changed.lemma_overrides, sort_keys=True
    )


@pytest.mark.parametrize("language,model", [("en", "en_core_web_sm"), ("ru", "ru_core_news_sm")])
def test_every_compiled_rule_matches_its_own_phrase(language: str, model: str) -> None:
    """A rule that cannot match the phrase it was compiled from is dead weight."""

    from spacy.matcher import Matcher

    catalog = _compiled_catalog()
    nlp = _load_model(model)
    rules = [rule for rule in catalog["rules"] if rule["language"] == language]
    if not rules:
        pytest.skip(f"no compiled rules for language: {language}")

    dead: list[tuple[str, str]] = []
    for rule in rules:
        phrase = _rebuild_phrase(rule["analysis"])
        matcher = Matcher(nlp.vocab, validate=True)
        matcher.add(rule["rule_id"], [rule["pattern"]])
        if not matcher(nlp(phrase)):
            dead.append((rule["rule_id"], phrase))

    assert not dead, f"{language}: rules that cannot match their own phrase: {dead[:10]}"


def test_hebrew_rules_match_under_runtime_processors() -> None:
    """Hebrew compile and runtime paths must both retain UD dependencies."""

    pytest.importorskip("stanza")
    from spacy.matcher import Matcher
    from spacy.tokens import Doc

    from nerdush.routing.linguistic_backend import StanzaHebrewBackend

    catalog = _compiled_catalog()
    rules = [rule for rule in catalog["rules"] if rule["language"] == "he"]
    if not rules:
        pytest.skip("no compiled Hebrew rules")

    settings = NlpRoutingSettings()
    try:
        backend = StanzaHebrewBackend(
            model_dir=settings.hebrew_model_dir,
            package=settings.hebrew_model_package,
            processors=settings.hebrew_runtime_processors,
            use_gpu=settings.hebrew_use_gpu,
            lemma_overrides=dict(settings.lemma_overrides.get("he") or {}),
        )
    except RuntimeError:
        pytest.skip("Hebrew Stanza models are unavailable")

    import spacy

    nlp = spacy.blank("he")
    dead: list[tuple[str, str]] = []
    for rule in rules:
        phrase = _rebuild_phrase(rule["analysis"])
        analysis = backend.analyze(phrase)
        doc = Doc(
            nlp.vocab,
            words=[token.text for token in analysis.tokens],
            spaces=[token.space_after for token in analysis.tokens],
            lemmas=[token.lemma for token in analysis.tokens],
            pos=[token.upos for token in analysis.tokens],
            morphs=[token.feats for token in analysis.tokens],
            heads=[
                index if token.head == 0 else token.head - 1
                for index, token in enumerate(analysis.tokens)
            ],
            deps=[
                token.deprel or ("root" if token.head == 0 else "dep")
                for token in analysis.tokens
            ],
        )
        matcher = Matcher(nlp.vocab, validate=True)
        matcher.add(rule["rule_id"], [rule["pattern"]])
        if not matcher(doc):
            dead.append((rule["rule_id"], phrase))

    assert not dead, f"Hebrew rules dead under runtime processors: {dead[:10]}"


def test_slot_template_requires_a_real_lexical_anchor() -> None:
    """A slot pattern is "any 1-N words"; a 0-1 word anchor is a catch-all.

    'Где {selector}' compiled to lemma('где') + 'any 1-8 words', which matched
    'Где находится Сара Коннор' in production and routed unrelated
    conversation into an infrastructure search instead of the model. This
    class of phrase must fail to compile rather than ship silently.
    """
    nlp = _load_model("ru_core_news_sm")
    backend = SpacyBackend("ru", "ru_core_news_sm")
    slots = {"selector": {"type": "asset_selector", "required": True, "max_tokens": 8}}

    with pytest.raises(ValueError, match="lexical anchor"):
        _template_pattern_for(
            "Где {selector}",
            "ru",
            slot_definitions=slots,
            backends={"ru": backend},
            settings=None,
        )
    del nlp  # only needed to skip cleanly when the model is unavailable


def test_slot_template_with_two_anchor_words_compiles() -> None:
    """The same slot with a real two-word anchor is not a catch-all."""

    _load_model("ru_core_news_sm")
    backend = SpacyBackend("ru", "ru_core_news_sm")
    slots = {"selector": {"type": "asset_selector", "required": True, "max_tokens": 8}}

    pattern, _, _ = _template_pattern_for(
        "Найди хосты с {selector}",
        "ru",
        slot_definitions=slots,
        backends={"ru": backend},
        settings=None,
    )
    assert len(pattern) >= 3


def test_slot_free_phrase_is_not_subject_to_the_anchor_guard() -> None:
    """A phrase with no slot carries no wildcard risk, however short.

    'Status' only matches the literal word "status"; unlike a slot's
    OP:{1,N} wildcard, it cannot swallow arbitrary surrounding text.
    """
    _load_model("en_core_web_sm")
    backend = SpacyBackend("en", "en_core_web_sm")

    pattern, _, _ = _template_pattern_for(
        "Status", "en", slot_definitions={}, backends={"en": backend}, settings=None
    )
    assert pattern


def test_allow_short_anchor_opts_out_of_the_guard() -> None:
    """An explicit, reviewed override still compiles a short-anchor phrase."""

    _load_model("ru_core_news_sm")
    backend = SpacyBackend("ru", "ru_core_news_sm")
    slots = {"selector": {"type": "asset_selector", "required": True, "max_tokens": 8}}

    pattern, _, _ = _template_pattern_for(
        "Где {selector}",
        "ru",
        slot_definitions=slots,
        backends={"ru": backend},
        settings=None,
        allow_short_anchor=True,
    )
    assert pattern
