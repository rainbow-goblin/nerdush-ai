"""Compile registered phrases with the same UD parser and shared v5 matcher."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
from string import Formatter
import tempfile

from nerdush.contracts.base import JsonObject, canonical_json, digest, strict_json
from nerdush.contracts.runtime_catalog import RuntimeCatalogManifest
from nerdush.contracts.understanding import CompiledRule, CompiledUnderstandingCatalog, SlotSemantics
from .grammar_frames import GrammarFrameMatcher, build_grammar_frame_v5, slot_surrogate, validate_grammar_frame

logger = logging.getLogger(__name__)
MIN_TEMPLATE_ANCHOR_TOKENS = 2


class CatalogInputs:
    def __init__(self, manifest: RuntimeCatalogManifest):
        self.manifest = manifest
        self.actions = {a.action_id: a for r in manifest.resources for a in r.actions}
        self.datasets = {d.dataset_id: d for r in manifest.resources for d in r.datasets}
        self.schemas = {s.schema_ref: s.document.unpack() for r in manifest.resources for s in r.schemas}
        self.paths = {p.path_id: p for r in manifest.resources for p in r.data_paths}
        self.freshness = {f.policy_id: f for r in manifest.resources for f in r.freshness}
        self.slots = {}
        for dataset in self.datasets.values():
            ref = self.actions[dataset.action_id].input_schema if dataset.kind == "action" else dataset.slot_schema
            schema = self.schemas[ref] if ref is not None else {"properties": {}}
            values = {}
            for name, prop in schema.get("properties", {}).items():
                policy = SlotSemantics.model_validate_json(canonical_json(prop.get("x-nerdush-slot", {})), strict=True)
                if policy.kind != "text" and prop.get("type") != "string":
                    raise ValueError("identity slots require string schemas")
                values[name] = (policy, name in schema.get("required", ()))
            self.slots[dataset.dataset_id] = values

    def template(self, dataset_id: str, phrase: str):
        names = [field for _, field, _, _ in Formatter().parse(phrase) if field is not None]
        if len(set(names)) != len(names):
            raise ValueError("a placeholder may occur only once in a phrase")
        markers = {name: slot_surrogate(self.slots[dataset_id][name][0].kind, i) for i, name in enumerate(names)}
        protected = phrase.format_map(markers)
        # Qualify names to prevent an unrelated dataset's host/text slot from
        # sharing another rule's fixed identity map.
        qualified = {name: dataset_id + "/" + name for name in names}
        definitions = {qualified[name]: {"type": policy.kind, "max_tokens": policy.max_tokens,
                                        "required": required}
                       for name, (policy, required) in self.slots[dataset_id].items() if name in qualified}
        return protected, markers, qualified, definitions


def input_fingerprint(inputs: CatalogInputs, parser) -> str:
    if not parser.ready or not parser.revision:
        raise RuntimeError("linguistic_backends_not_ready")
    return digest({"compiler": "nerdush-understanding-compiler/v1", "parser": parser.revision,
        "catalog": inputs.manifest.summary.nlp_catalog_digest, "code": inputs.manifest.policy.code_revision})


def compile_catalog(manifest: RuntimeCatalogManifest, parser) -> CompiledUnderstandingCatalog:
    inputs = CatalogInputs(manifest)
    fingerprint = input_fingerprint(inputs, parser)
    if set(parser.languages) != set(manifest.policy.required_languages):
        raise ValueError("parser_catalog_languages_mismatch")
    rules = []
    for dataset in sorted(inputs.datasets.values(), key=lambda d: d.dataset_id):
        for number, phrase in enumerate(dataset.phrases):
            protected, markers, qualified, definitions = inputs.template(dataset.dataset_id, phrase)
            document = parser.parse(dataset.language, protected)
            # One parse of a source phrase; self-match uses this exact analysis.
            tokens = document.tokens
            if any(sum(t.text == marker for t in tokens) != 1 for marker in markers.values()):
                raise ValueError(f"split_or_missing_slot_marker:{dataset.dataset_id}:{number}")
            phrase_policy = (dataset.phrase_policies[number]
                             if dataset.phrase_policies else None)
            match_scope = ("evidence" if dataset.kind == "evidence" else
                           phrase_policy.match_scope if phrase_policy is not None
                           else "full_utterance")
            if phrase_policy is not None:
                anchor_tokens = sum(
                    token.text not in markers.values()
                    and token.upos != "PUNCT" and bool(token.text.strip())
                    for token in tokens
                )
                if (anchor_tokens < MIN_TEMPLATE_ANCHOR_TOKENS
                        and not phrase_policy.allow_short_anchor):
                    raise ValueError(
                        f"short_nlp_phrase_requires_review:{dataset.dataset_id}:{number}")
                if (anchor_tokens < MIN_TEMPLATE_ANCHOR_TOKENS
                        and match_scope != "full_utterance"):
                    raise ValueError(
                        f"short_nlp_phrase_requires_full_utterance:{dataset.dataset_id}:{number}")
            frame = build_grammar_frame_v5(dataset.language, tokens,
                marker_to_slot={marker: qualified[name] for name, marker in markers.items()},
                slot_definitions=definitions,
                match_scope=match_scope)
            frame["slot_order"] = list(qualified.values())
            frame["requires_verified_asset"] = any(v["type"] == "asset_ref" for v in definitions.values())
            if dataset.kind == "evidence":
                frame["reject_unmatched_predicates"] = False
                frame["reject_unmatched_content"] = False
            rule_id = dataset.dataset_id + ":phrase:" + str(number)
            fixed = {qualified[name]: {i: marker for i, token in enumerate(tokens) if token.text == marker}
                     for name, marker in markers.items()}
            diagnostics = {}
            if not GrammarFrameMatcher({rule_id: frame}, expected_schema=manifest.policy.grammar_schema)(
                    tokens, fixed_slots=fixed, require_fixed_asset_slots=True, diagnostics=diagnostics):
                raise ValueError(f"compiled_rule_self_match_failed:{rule_id}:{diagnostics['rule_reasons']}")
            rules.append(CompiledRule(rule_id=rule_id, dataset_id=dataset.dataset_id, language=dataset.language,
                source_text=phrase, protected_text=protected,
                grammar_frame=JsonObject.from_value("nerdush-ud-grammar-frame/v5", frame)))
        logger.info("V2_NLP_DATASET_COMPILED dataset_id=%s language=%s rules=%s",
                    dataset.dataset_id, dataset.language, len(dataset.phrases))
    compiled = CompiledUnderstandingCatalog(input_fingerprint=fingerprint, parser_revision=parser.revision,
        languages=tuple(sorted(manifest.policy.required_languages)), rules=tuple(rules))
    verify_catalog(compiled, manifest, parser)
    return compiled


def verify_catalog(compiled, manifest, parser) -> None:
    inputs = CatalogInputs(manifest)
    if compiled.input_fingerprint != input_fingerprint(inputs, parser) or compiled.parser_revision != parser.revision:
        raise ValueError("compiled_catalog_input_mismatch")
    expected = {(d.dataset_id, i): phrase for d in inputs.datasets.values() for i, phrase in enumerate(d.phrases)}
    actual = {r.rule_id: r for r in compiled.rules}
    if set(actual) != {d + ":phrase:" + str(i) for d, i in expected}:
        raise ValueError("compiled_catalog_incomplete")
    if set(compiled.languages) != set(manifest.policy.required_languages):
        raise ValueError("compiled_catalog_language_mismatch")
    for (dataset_id, i), phrase in expected.items():
        rule = actual[dataset_id + ":phrase:" + str(i)]
        dataset = inputs.datasets[dataset_id]
        if rule.dataset_id != dataset_id or rule.source_text != phrase or rule.language != dataset.language:
            raise ValueError("compiled_catalog_source_mismatch")
        frame = rule.grammar_frame.unpack()
        validate_grammar_frame(frame)
        if frame.get("language") != rule.language:
            raise ValueError("compiled_frame_language_mismatch")
        if rule.protected_text != inputs.template(dataset_id, phrase)[0]:
            raise ValueError("compiled_template_mismatch")


@dataclass(frozen=True)
class CompilationStatus:
    catalog: CompiledUnderstandingCatalog
    cache_hit: bool
    reason: str


def ensure_catalog(manifest: RuntimeCatalogManifest, parser, cache_file: Path) -> CompilationStatus:
    """Explicit caller-owned cache path; no runtime defaults or pickle loading."""
    try:
        envelope = strict_json(cache_file.read_text(encoding="utf-8"))
        candidate = CompiledUnderstandingCatalog.model_validate_json(canonical_json(envelope["catalog"]), strict=True)
        if candidate.fingerprint() != envelope["checksum"]:
            raise ValueError("compiled_catalog_checksum_mismatch")
        verify_catalog(candidate, manifest, parser)
    except (OSError, ValueError, KeyError, TypeError):
        logger.info("V2_NLP_CACHE_MISS reason=missing_changed_or_invalid")
    else:
        logger.info("V2_NLP_CACHE_HIT fingerprint=%s", candidate.input_fingerprint)
        return CompilationStatus(candidate, True, "verified_inputs_and_payload")
    candidate = compile_catalog(manifest, parser)
    envelope = canonical_json({"catalog": candidate.model_dump(mode="json"), "checksum": candidate.fingerprint()})
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache_file.parent,
                                         prefix=cache_file.name + ".", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(envelope + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(cache_file)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    logger.info("V2_NLP_CACHE_READY fingerprint=%s rules=%s", candidate.input_fingerprint, len(candidate.rules))
    return CompilationStatus(candidate, False, "compiled_and_self_matched")
