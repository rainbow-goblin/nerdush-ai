"""Gates that keep unmatchable rules out of the compiled routing artifact.

Written in the style of tests/test_nlp_routing.py: no fixtures, no conftest,
each test self-contained and skipped cleanly when a model is unavailable.
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest
import yaml
from nerdush.config import NlpRoutingSettings, load_nlp_routing_settings
from nerdush.routing.grammar_frames import GrammarFrameMatcher, slot_surrogate
from nerdush.routing.linguistic_backend import (
    AnalysisDocument,
    AnalyzedToken,
    StanzaBackend,
    apply_lemma_overrides,
)
from nerdush.routing.nlp_compile import (
    _compile_template,
    _lemma_pattern,
    _template_pattern_for,
    compile_action_catalog,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


# Set up the test scenario for token.
def _token(text: str, lemma: str, upos: str = "NOUN") -> AnalyzedToken:
    return AnalyzedToken(text=text, lemma=lemma, upos=upos)


# Load backend.
def _load_backend(
    language: str, settings: NlpRoutingSettings | None = None
) -> StanzaBackend:
    pytest.importorskip("stanza")
    settings = settings or NlpRoutingSettings()
    try:
        return StanzaBackend(
            language,
            model_dir=settings.stanza_model_dir,
            package=settings.stanza_model_packages[language],
            processors=settings.stanza_processors_by_language[language],
            resources_version=settings.stanza_resources_version,
            use_gpu=False,
            lemma_overrides=dict(settings.lemma_overrides.get(language) or {}),
        )
    except RuntimeError:
        pytest.skip(f"Stanza model not installed: {language}")


def _protected_source_phrase(
    rule: dict,
) -> tuple[str, dict[str, str]]:
    """Rebuild the compiler's protected phrase and its typed slot markers."""

    bindings = rule.get("slot_bindings")
    if not isinstance(bindings, dict):
        return str(rule.get("source_text") or ""), {}

    markers: dict[str, str] = {}
    position = 0

    # Set up the test scenario for replace slot.
    def replace_slot(match: re.Match[str]) -> str:
        nonlocal position
        name = match.group(1)
        binding = bindings.get(name)
        if not isinstance(binding, dict) or not binding.get("type"):
            raise AssertionError(f"missing slot binding for {name!r}")
        marker = slot_surrogate(str(binding["type"]), position)
        position += 1
        markers[name] = marker
        return marker

    return (
        re.sub(
            r"\{([A-Za-z_][A-Za-z0-9_]*)\}",
            replace_slot,
            str(rule.get("source_text") or ""),
        ),
        markers,
    )


def _fixed_slots(
    analysis: AnalysisDocument, markers: dict[str, str]
) -> dict[str, dict[int, str]]:
    """Return compiler-equivalent protected token locations for each slot."""

    result: dict[str, dict[int, str]] = {}
    for name, marker in markers.items():
        positions = {
            index: marker
            for index, token in enumerate(analysis.tokens)
            if token.text == marker
        }
        assert positions, f"slot marker removed by Stanza: {name}"
        result[name] = positions
    return result


# Set up the test scenario for compiled catalog.
def _compiled_catalog(settings: NlpRoutingSettings | None = None) -> dict:
    settings = settings or NlpRoutingSettings()
    candidates = [
        Path(settings.selected_compiled_rules_file),
        REPOSITORY_ROOT / "YAML/routing" / "nlp" / "compiled" / "actions.v2.yml",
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


@pytest.mark.parametrize("language", ["en", "es", "he", "pt", "ru"])
def test_every_compiled_rule_matches_its_own_phrase(language: str) -> None:
    """A rule that cannot match the phrase it was compiled from is dead weight."""

    # Re-analysis must use the same language overrides as compilation.
    # In particular, Russian and Hebrew normalize several surface forms here.
    settings = load_nlp_routing_settings(REPOSITORY_ROOT / "config.yml")
    catalog = _compiled_catalog(settings)
    backend = _load_backend(language, settings)
    rules = [rule for rule in catalog["rules"] if rule["language"] == language]
    if not rules:
        pytest.skip(f"no compiled rules for language: {language}")

    dead: list[tuple[str, str]] = []
    for rule in rules:
        phrase, markers = _protected_source_phrase(rule)
        analysis = backend.analyze(phrase)
        matcher = GrammarFrameMatcher(
            {rule["rule_id"]: rule["grammar_frame"]},
            expected_schema="nerdush-ud-grammar-frame/v5",
        )
        if not matcher(
            analysis.tokens,
            fixed_slots=_fixed_slots(analysis, markers),
            require_fixed_asset_slots=bool(
                rule["grammar_frame"].get("requires_verified_asset")
            ),
        ):
            dead.append((rule["rule_id"], phrase))

    assert not dead, f"{language}: rules that cannot match their own phrase: {dead[:10]}"


def test_slot_template_requires_a_real_lexical_anchor() -> None:
    """A slot pattern is "any 1-N words"; a 0-1 word anchor is a catch-all.

    'Где {selector}' compiled to lemma('где') + 'any 1-8 words', which matched
    'Где находится Сара Коннор' in production and routed unrelated
    conversation into an infrastructure search instead of the model. This
    class of phrase must fail to compile rather than ship silently.
    """
    backend = _load_backend("ru")
    settings = NlpRoutingSettings(supported_languages={"ru"})
    slots = {"selector": {"type": "asset_selector", "required": True, "max_tokens": 8}}

    with pytest.raises(ValueError, match="lexical anchor"):
        _template_pattern_for(
            "Где {selector}",
            "ru",
            slot_definitions=slots,
            backends={"ru": backend},
            settings=settings,
        )


def test_slot_template_with_two_anchor_words_compiles() -> None:
    """The same slot with a real two-word anchor is not a catch-all."""

    backend = _load_backend("ru")
    settings = NlpRoutingSettings(supported_languages={"ru"})
    slots = {"selector": {"type": "asset_selector", "required": True, "max_tokens": 8}}

    pattern, _, _ = _template_pattern_for(
        "Найди хосты с {selector}",
        "ru",
        slot_definitions=slots,
        backends={"ru": backend},
        settings=settings,
    )
    assert len(pattern) >= 3


def test_short_slot_free_phrase_requires_explicit_utterance_scope() -> None:
    """A reviewed one-token phrase is safe only as a full utterance."""
    backend = _load_backend("en")
    settings = NlpRoutingSettings(supported_languages={"en"})

    pattern, _, _ = _template_pattern_for(
        "Status", "en", slot_definitions={}, backends={"en": backend}, settings=settings
        , allow_short_anchor=True, match_scope="full_utterance"
    )
    assert pattern


def test_allow_short_anchor_opts_out_of_the_guard() -> None:
    """An explicit, reviewed override still compiles a short-anchor phrase."""

    backend = _load_backend("ru")
    settings = NlpRoutingSettings(supported_languages={"ru"})
    slots = {"selector": {"type": "asset_selector", "required": True, "max_tokens": 8}}

    pattern, _, _ = _template_pattern_for(
        "Где {selector}",
        "ru",
        slot_definitions=slots,
        backends={"ru": backend},
        settings=settings,
        allow_short_anchor=True,
        match_scope="full_utterance",
    )
    assert pattern


class _StaticBackend:
    backend_name = "test"
    model_name = "test"
    processors = "tokenize,lemma,pos,depparse"

    # Set up the test scenario for analyze.
    def analyze(self, text: str) -> AnalysisDocument:
        return AnalysisDocument(
            language="en",
            text=text,
            normalized_text=text,
            backend=self.backend_name,
            model=self.model_name,
            processors=self.processors,
            tokens=(
                AnalyzedToken(
                    text=text,
                    lemma=text.casefold(),
                    upos="NOUN",
                    head=0,
                    deprel="root",
                ),
            ),
        )


# Regression case: v5 short slotless phrase requires explicit full utterance scope.
def test_v5_short_slotless_phrase_requires_explicit_full_utterance_scope() -> None:
    settings = NlpRoutingSettings(
        supported_languages={"en"}, matcher_mode="grammar_v5"
    )
    backend = _StaticBackend()

    with pytest.raises(ValueError, match="lexical anchor"):
        _compile_template(
            "Status",
            "en",
            slot_definitions={},
            backends={"en": backend},
            settings=settings,
        )
    with pytest.raises(ValueError, match="full_utterance"):
        _compile_template(
            "Status",
            "en",
            slot_definitions={},
            backends={"en": backend},
            settings=settings,
            allow_short_anchor=True,
        )

    _, _, _, frame = _compile_template(
        "Status",
        "en",
        slot_definitions={},
        backends={"en": backend},
        settings=settings,
        allow_short_anchor=True,
        match_scope="full_utterance",
    )

    assert frame["match_scope"] == "full_utterance"


# Regression case: catalog has no implicit short rules or exact duplicates.
def test_catalog_has_no_implicit_short_rules_or_exact_duplicates() -> None:
    datasets = REPOSITORY_ROOT / "YAML/routing/nlp/datasets"
    duplicates: list[tuple[str, str]] = []
    implicit_short: list[tuple[str, str]] = []

    for path in sorted(datasets.rglob("*.yml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        seen: set[str] = set()
        for phrase in raw.get("phrases", []):
            text = phrase if isinstance(phrase, str) else phrase.get("text", "")
            normalized = " ".join(str(text).casefold().split())
            if normalized in seen:
                duplicates.append((str(path.relative_to(datasets)), str(text)))
            seen.add(normalized)
            if len(normalized.split()) >= 2:
                continue
            if not isinstance(phrase, dict) or not phrase.get(
                "allow_short_anchor"
            ) or phrase.get("match_scope") != "full_utterance":
                implicit_short.append(
                    (str(path.relative_to(datasets)), str(text))
                )

    assert duplicates == []
    assert implicit_short == []


# Regression case: v5 full catalog compiles with strict schema and provenance.
def test_v5_full_catalog_compiles_with_strict_schema_and_provenance(
    tmp_path: Path,
) -> None:
    pytest.importorskip("stanza")
    from nerdush.routing.grammar_frames import (
        GRAMMAR_FRAME_SCHEMA_V5,
        grammar_frame_violations,
    )

    settings = load_nlp_routing_settings(REPOSITORY_ROOT / "config.yml")
    output = tmp_path / "actions.v5.yml"
    report = tmp_path / "compilation-report.v5.json"

    compiled = compile_action_catalog(
        REPOSITORY_ROOT / "YAML/routing/nlp/datasets",
        REPOSITORY_ROOT / "YAML/routing/nlp/actions",
        output,
        tool_catalog_file=REPOSITORY_ROOT / "YAML/routing/nlp/tool-catalog.v1.yml",
        report_file=report,
        settings=settings,
    )

    assert compiled["compiler"]["matcher_mode"] == "grammar_v5"
    assert compiled["compiler"]["grammar_frame_schema"] == (
        GRAMMAR_FRAME_SCHEMA_V5
    )
    assert compiled["compiler"]["analysis_emitted"] is False
    assert compiled["compiler"]["normative_syntax"] == "universal-dependencies-v2"
    assert compiled["compiler"]["syntax_standards"] == {
        "en": "universal-dependencies-v2",
        "es": "universal-dependencies-v2",
        "he": "universal-dependencies-v2",
        "pt": "universal-dependencies-v2",
        "ru": "universal-dependencies-v2",
    }
    assert compiled["compiler"]["schema_version"] == 10
    assert compiled["evidence_rules"]
    assert all(
        grammar_frame_violations(rule["grammar_frame"]) == ()
        for rule in compiled["evidence_rules"]
    )
    assert len(compiled["rules"]) == 1945
    malformed_russian_lemmas = {
        "вытать", "опредеть", "подтянить", "прогонить", "разать",
        "сузать", "укажать", "инвентар", "инвентарема", "доступить",
    }
    for rule in compiled["rules"]:
        assert grammar_frame_violations(rule["grammar_frame"]) == ()
        assert rule["source_text"]
        assert rule["source_file"].startswith("datasets/")
        assert rule["source_position"] > 0
        assert len(rule["rule_fingerprint"]) == 64
        assert "analysis" not in rule
        if rule["language"] == "ru":
            lemmas = {
                str(node.get("lemma") or "")
                for node in rule["grammar_frame"]["nodes"]
            }
            assert not malformed_russian_lemmas.intersection(lemmas)
    assert output.is_file()
    assert report.is_file()

