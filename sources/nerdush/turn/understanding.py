"""Meaning resolution only: one UD pass, one matcher, optional tool-free fallback."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable

from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.evidence import EvidenceKey, EvidenceRequirement
from nerdush.contracts.identity import Problem, Scope, TargetRef
from nerdush.contracts.input import TurnInput
from nerdush.contracts.intent import ActionRequest, FollowUp, IntentResolution
from nerdush.contracts.invariants import check_intent
from nerdush.contracts.linguistics import UDAnalysis
from nerdush.contracts.memory import MemorySnapshot
from nerdush.contracts.memory_runtime import parent_matches
from nerdush.contracts.policy import OutputPolicy
from nerdush.contracts.runtime_catalog import RuntimeCatalogManifest
from nerdush.contracts.target_bindings import bound_targets, target_value
from nerdush.contracts.understanding import (
    AdaptiveMeaning,
    AdaptiveUnderstandingPort,
    CompiledUnderstandingCatalog,
    EntitySnapshot,
    ExplicitUnderstanding,
    LinguisticSettings,
    UnderstandingRequest,
    UnderstandingResult,
)
from nerdush.nlp.analysis import canonical_analysis, matcher_tokens
from nerdush.nlp.catalog import CatalogInputs, verify_catalog
from nerdush.nlp.entities import EntityIndex, PreparedText, normalized
from nerdush.nlp.grammar_frames import GrammarFrameMatcher
from nerdush.observability.logging import diagnostics, safe_diagnostic_payload

logger = logging.getLogger(__name__)
_INTERNAL_ERROR_CODE = re.compile(r"[a-z][a-z0-9_.:-]*")
_FOLLOW_UP_PREFIXES = {
    "en": ("and ", "also ", "again ", "what about ", "why", "then "),
    "es": ("y ", "también ", "otra vez", "qué hay de ", "por qué", "entonces "),
    "he": ("ו", "גם ", "ומה ", "למה", "אז "),
    "pt": ("e ", "também ", "novamente", "e quanto ", "por quê", "então "),
    "ru": ("а ", "и ", "ещё ", "снова", "что насчёт ", "почему", "тогда "),
}
_DOMAIN_SOURCE_CUES = {
    "en": frozenset({"from", "via"}),
    "es": frozenset({"desde", "segun", "según", "via", "vía"}),
    "he": frozenset({"דרך", "מתוך"}),
    "pt": frozenset({"desde", "via"}),
    "ru": frozenset({"из", "через", "согласно"}),
}
_ASSET_ROLE_CUES = {
    "en": frozenset({"asset", "host", "machine", "node", "server"}),
    "es": frozenset({"activo", "host", "maquina", "máquina", "nodo", "servidor"}),
    "he": frozenset({"מארח", "מכונה", "נכס", "שרת"}),
    "pt": frozenset({"ativo", "host", "maquina", "máquina", "no", "nó", "servidor"}),
    "ru": frozenset({"актив", "машина", "сервер", "узел", "хост"}),
}


def _contract_failure_details(error: Exception) -> str:
    if type(error).__name__ == "ValidationError" and callable(getattr(error, "errors", None)):
        return safe_diagnostic_payload({"validation_errors": [
            {"location": ".".join(str(part) for part in item["loc"]),
             "type": item["type"]}
            for item in error.errors(include_url=False, include_context=False,
                                     include_input=False)
        ]})
    message = str(error)
    if _INTERNAL_ERROR_CODE.fullmatch(message):
        return safe_diagnostic_payload({"code": message})
    return safe_diagnostic_payload({"error_type": type(error).__name__})


def _follow_up_signals(turn: TurnInput, analysis: UDAnalysis,
                       prior_intent: IntentResolution | None,
                       mentioned_targets: tuple[TargetRef, ...]) -> tuple[str, ...]:
    """Conservatively expose prior intent only for explicit continuation evidence."""
    if prior_intent is None:
        return ()
    signals = set()
    if any(item.kind == "reply" for item in turn.quoted_context):
        signals.add("reply")
    text = turn.user_text.casefold().strip()
    if any(text == prefix.strip() or text.startswith(prefix)
           for prefix in _FOLLOW_UP_PREFIXES.get(turn.language, ())):
        signals.add("continuation_marker")
    content = [token for token in analysis.tokens if token.upos != "PUNCT"]
    for token in content:
        features = {feature.name: feature.value for feature in token.features}
        if token.upos == "PRON" and (
                features.get("Person") == "3"
                or features.get("PronType") in {"Dem", "Rel"}
                or (features.get("Poss") == "Yes" and features.get("Person") == "3")):
            signals.add("referential_pronoun")
    if mentioned_targets and len(content) <= 3:
        signals.add("target_fragment")
    if (prior_intent.status == "resolved" and len(content) <= 2
            and not any(token.upos in {"VERB", "AUX", "INTJ"} for token in content)
            and not any(any(feature.name == "PronType" and feature.value == "Int"
                            for feature in token.features) for token in content)
            and any(token.upos in {"NOUN", "PROPN", "ADJ"} for token in content)):
        signals.add("ellipsis")
    return tuple(sorted(signals))


class UnderstandingService:
    def __init__(self, manifest: RuntimeCatalogManifest, compiled: CompiledUnderstandingCatalog, parser,
                 settings: LinguisticSettings, entity_source: Callable[[Scope], EntitySnapshot],
                 validate_payload: Callable, adaptive: AdaptiveUnderstandingPort | None = None,
                 default_collection_id: str | None = None):
        verify_catalog(compiled, manifest, parser)
        self._inputs = CatalogInputs(manifest)
        self._parser, self._settings = parser, settings
        self._entities, self._validate_payload, self._adaptive = entity_source, validate_payload, adaptive
        self._default_collection_id = default_collection_id
        self._rules = {r.rule_id: r for r in compiled.rules}
        self._domain_terms = frozenset(
            identifier.split(".", 1)[0].replace("_", " ").casefold()
            for identifier in (*self._inputs.actions, *self._inputs.paths)
            if "." in identifier
        )
        self._matchers = {lang: GrammarFrameMatcher({r.rule_id: r.grammar_frame.unpack()
            for r in compiled.rules if r.language == lang}, expected_schema=manifest.policy.grammar_schema)
            for lang in compiled.languages}

    def _domain_alias_role(self, turn: TurnInput, mention) -> str:
        """Separate a capability name from an identically named asset conservatively."""
        if len(mention.candidates) != 1:
            return "asset"
        surface = normalized(mention.surface, turn.language).casefold()
        if surface not in self._domain_terms:
            return "asset"
        text = normalized(turn.user_text, turn.language)
        before = re.findall(r"[^\W_]+", text[:mention.start].casefold())[-2:]
        after = re.findall(r"[^\W_]+", text[mention.end:].casefold())[:2]
        asset_cues = _ASSET_ROLE_CUES.get(turn.language, frozenset())
        if (before and before[-1] in asset_cues) or (after and after[0] in asset_cues):
            return "asset"
        if any(word in _DOMAIN_SOURCE_CUES.get(turn.language, frozenset()) for word in before):
            return "domain"
        return "ambiguous"

    def _prepare(self, turn: TurnInput):
        if turn.catalog_digest != self._inputs.manifest.summary.fingerprint():
            raise ValueError("understanding_catalog_snapshot_mismatch")
        snapshot = self._entities(turn.scope)
        if snapshot.scope != turn.scope:
            raise ValueError("entity_snapshot_scope_mismatch")
        index = EntityIndex(snapshot)
        prepared = index.prepare(turn.user_text, turn.language)
        source = normalized(turn.user_text, turn.language)
        rendered, retained, ambiguous, cursor = [], [], [], 0
        for mention in prepared.mentions:
            rendered.append(source[cursor:mention.start])
            role = self._domain_alias_role(turn, mention)
            if role == "asset":
                rendered.append(mention.marker or mention.surface)
                retained.append(mention)
            else:
                # Let reviewed domain phrases and the classifier see the real
                # capability word instead of a synthetic asset placeholder.
                rendered.append(source[mention.start:mention.end])
                if role == "ambiguous":
                    ambiguous.append(mention)
            cursor = mention.end
        rendered.append(source[cursor:])
        return index, PreparedText("".join(rendered), tuple(retained)), tuple(ambiguous)

    async def analyze(self, turn: TurnInput) -> UDAnalysis:
        _, prepared, _ = self._prepare(turn)
        document = await asyncio.to_thread(self._parser.parse, turn.language, prepared.text)
        return canonical_analysis(turn, document, self._parser.revision)

    async def resolve(self, turn: TurnInput, memory: MemorySnapshot, analysis: UDAnalysis | None = None,
                      *, prior_intent: IntentResolution | None = None,
                      explicit: ExplicitUnderstanding | None = None) -> IntentResolution:
        return (await self.understand(turn, memory, analysis, prior_intent=prior_intent, explicit=explicit)).intent

    async def understand(self, turn: TurnInput, memory: MemorySnapshot, analysis: UDAnalysis | None = None,
                         *, prior_intent: IntentResolution | None = None,
                         explicit: ExplicitUnderstanding | None = None) -> UnderstandingResult:
        if memory.scope != turn.scope or memory.fingerprint() != turn.memory_snapshot_digest:
            raise ValueError("understanding_memory_snapshot_mismatch")
        index, prepared, domain_ambiguities = self._prepare(turn)
        log_policy = diagnostics()
        request_context = f" request_key={turn.request_key}" if log_policy.request_ids else ""
        if log_policy.user_text:
            logger.debug("UNDERSTANDING_INPUT language=%s user_text=%s%s",
                         turn.language, safe_diagnostic_payload(turn.user_text), request_context)
        explicit = explicit or ExplicitUnderstanding()
        if (prior_intent is not None
                and (prior_intent.scope != turn.scope
                     or not parent_matches(memory, prior_intent.turn_id,
                                           prior_intent.fingerprint()))):
            raise ValueError("follow_up_parent_not_in_current_memory")
        output = explicit.output or OutputPolicy(shape="text", language=turn.language)
        mentioned_targets = {m.candidates[0].target_id: m.candidates[0]
                             for m in prepared.mentions if len(m.candidates) == 1}
        targets = {}
        for target in explicit.targets:
            if index.target(target.target_id) != target:
                raise ValueError("explicit_target_not_canonical")
            targets[target.target_id] = target
        obligations = list(explicit.obligations)
        for requirement in obligations:
            targets.setdefault(requirement.key.target_id, index.target(requirement.key.target_id))
        if any(r.key.target_id not in targets or r.key.data_path not in self._inputs.paths
               or targets[r.key.target_id].kind != self._inputs.paths[r.key.data_path].scope for r in obligations):
            raise ValueError("explicit_obligation_not_registered_or_targeted")
        candidates: dict[str, ActionRequest] = {}
        pending: set[str] = set()
        matched_ids: set[str] = set()
        used = False

        def finish(status, kind, code=None, *, source=None, confidence=0.0, objective=None,
                   actions=(), follow_up=None, unresolved=(), chosen_output=None, consultation=None):
            intent = IntentResolution(turn_id=turn.turn_id, scope=turn.scope, input_digest=turn.fingerprint(),
                source=source or ("ud" if analysis is not None else "explicit"), status=status, kind=kind,
                objective=objective or turn.user_text, confidence=confidence,
                analysis_id=analysis.analysis_id if analysis is not None else None,
                analysis_digest=analysis.fingerprint() if analysis is not None else None,
                matched_rule_ids=tuple(sorted(matched_ids)), targets=tuple(targets[k] for k in sorted(targets)),
                actions=tuple(actions), obligations=tuple(sorted(obligations, key=lambda r: r.requirement_id)),
                unresolved_mentions=tuple(unresolved), follow_up=follow_up or FollowUp(mode="standalone"),
                output=chosen_output or output, requested_consultation=explicit.consultation or consultation,
                problems=() if code is None else (Problem(code=code, message=code.replace("_", " "),
                                                         related_ids=tuple(sorted(pending))),))
            check_intent(turn, intent, analysis)
            if log_policy.understanding_details:
                logger.debug("UNDERSTANDING_DECISION details=%s%s", safe_diagnostic_payload({
                    "status": intent.status,
                    "kind": intent.kind,
                    "source": intent.source,
                    "confidence": intent.confidence,
                    "matched_rule_ids": intent.matched_rule_ids,
                    "action_ids": [action.action_id for action in intent.actions],
                    "target_ids": [target.target_id for target in intent.targets],
                    "information_needs": [
                        {"target_id": requirement.key.target_id,
                         "data_path": requirement.key.data_path}
                        for requirement in intent.obligations
                    ],
                    "follow_up": intent.follow_up.mode,
                    "problem_codes": [problem.code for problem in intent.problems],
                }), request_context)
            return UnderstandingResult(analysis=analysis, intent=intent, adaptive_used=used)

        if turn.language not in self._matchers:
            return finish("unsupported", "clarification", "unsupported_language")
        if turn.language_confidence is not None and turn.language_confidence < self._settings.language_confidence_floor:
            return finish("ambiguous", "clarification", "language_confidence_too_low")
        if analysis is None:
            try:
                document = await asyncio.to_thread(self._parser.parse, turn.language, prepared.text)
                analysis = canonical_analysis(turn, document, self._parser.revision)
            except Exception as error:
                logger.error("UNDERSTANDING_UD_FAILED code=ud_analysis_failed error_type=%s%s",
                             type(error).__name__, request_context,
                             exc_info=log_policy.exception_tracebacks)
                return finish("failed", "clarification", "ud_analysis_failed")
        if (analysis.turn_id, analysis.input_digest, analysis.language, analysis.parser_revision,
            analysis.analyzed_text_digest) != (turn.turn_id, turn.fingerprint(), turn.language,
            self._parser.revision, digest(normalized(prepared.text, turn.language))):
            raise ValueError("supplied_ud_analysis_mismatch")
        tokens = matcher_tokens(analysis)
        if log_policy.understanding_details:
            logger.debug("UNDERSTANDING_UD_ANALYSIS details=%s%s", safe_diagnostic_payload({
                "analysis_id": analysis.analysis_id,
                "language": analysis.language,
                "parser_revision": analysis.parser_revision,
                "ud_rows": [
                    {
                        "sentence": token.sentence,
                        "index": token.index,
                        "head": token.head,
                        "upos": token.upos,
                        "deprel": token.deprel,
                        "features": {feature.name: feature.value for feature in token.features},
                        **({"text": token.text, "lemma": token.lemma}
                           if log_policy.user_text else {}),
                    }
                    for token in analysis.tokens
                ],
            }), request_context)
        fixed, token_targets = {}, {}
        for mention in prepared.mentions:
            if mention.marker is None:
                continue
            positions = [i for i, token in enumerate(tokens) if token.text == mention.marker]
            if len(positions) != 1:
                return finish("failed", "clarification", "identity_marker_split_or_collision")
            token_targets[positions[0]] = mention.candidates[0]
        for dataset_id, slots in self._inputs.slots.items():
            for name, (policy, _) in slots.items():
                if policy.kind == "text":
                    continue
                expected_kind = "collection" if policy.kind == "asset_selector" else "entity"
                fixed[dataset_id + "/" + name] = {i: target.canonical_name for i, target in token_targets.items()
                    if target.kind == expected_kind and (policy.entity_type is None or target.entity_type == policy.entity_type)}
        match_diagnostics = {}
        matches = await asyncio.to_thread(self._matchers[turn.language], tokens, fixed_slots=fixed,
                                         require_fixed_asset_slots=True,
                                         diagnostics=match_diagnostics)
        logger.debug("UNDERSTANDING_UD_MATCH language=%s matches=%s%s",
                     turn.language, len(matches), request_context)
        if log_policy.understanding_details:
            rule_reasons = match_diagnostics.get("rule_reasons", {})
            rejected = {}
            for rule_id, reason in sorted(rule_reasons.items()):
                if reason != "matched":
                    rejected.setdefault(reason, []).append(rule_id)
            logger.debug("UNDERSTANDING_UD_DIAGNOSTICS details=%s%s", safe_diagnostic_payload({
                "checked_rule_ids": sorted(rule_reasons),
                "matched_rule_ids": sorted({match.rule_id for match in matches}),
                "rejected_rule_ids": rejected,
                "reason_counts": match_diagnostics.get("reason_counts", {}),
                "pruned_by_index": match_diagnostics.get("pruned_by_index", 0),
            }), request_context)
        matched_domains = set()
        for match in matches:
            dataset = self._inputs.datasets[self._rules[match.rule_id].dataset_id]
            identifiers = ((*dataset.data_paths,)
                           if dataset.action_id is None else (dataset.action_id, *dataset.data_paths))
            matched_domains.update(identifier.split(".", 1)[0].replace("_", " ").casefold()
                                   for identifier in identifiers if "." in identifier)
        unresolved_domains = [mention for mention in domain_ambiguities
                              if mention.surface.casefold() not in matched_domains]
        if unresolved_domains:
            for mention in unresolved_domains:
                pending.add("domain:" + mention.surface.casefold())
                pending.update(target.target_id for target in mention.candidates)
            return finish("ambiguous", "clarification", "ambiguous_domain_or_asset",
                          unresolved=tuple(mention.surface for mention in unresolved_domains))
        collision = [m.surface for m in prepared.mentions if len(m.candidates) != 1]
        for match in sorted(matches, key=lambda m: (m.rule_id, m.start, m.end)):
            rule = self._rules[match.rule_id]
            dataset = self._inputs.datasets[rule.dataset_id]
            slots = self._inputs.slots[dataset.dataset_id]
            values = {name: match.slots[dataset.dataset_id + "/" + name] for name in slots
                      if dataset.dataset_id + "/" + name in match.slots}
            selected, selected_fields = {}, {}
            valid = True
            for name, (policy, _) in slots.items():
                if policy.kind == "text" or name not in values:
                    continue
                found = [target for target in token_targets.values() if target.canonical_name == values[name]
                         and target.kind == ("collection" if policy.kind == "asset_selector" else "entity")
                         and (policy.entity_type is None or target.entity_type == policy.entity_type)]
                if len({t.target_id for t in found}) != 1:
                    valid = False
                    break
                selected[found[0].target_id] = found[0]
                selected_fields[name] = found[0]
            if not valid:
                continue
            if dataset.kind == "action":
                action = self._inputs.actions[dataset.action_id]
                try:
                    properties = self._inputs.schemas[action.input_schema].get("properties", {})
                    values.update((name, target_value(properties[name], target))
                                  for name, target in selected_fields.items())
                    args = JsonObject.from_value(action.input_schema, values)
                    validated = self._validate_payload(args)
                    args = JsonObject.from_value(action.input_schema, validated.model_dump(mode="json"))
                except ValueError:
                    continue
                candidate = ActionRequest(action_id=action.action_id, arguments=args)
                candidates[candidate.fingerprint()] = candidate
                paths = set(action.data_paths) | set(dataset.data_paths)
                if not selected and self._default_collection_id is not None:
                    target = index.target(self._default_collection_id)
                    if target.kind != "collection":
                        raise ValueError("default_scope_must_be_collection")
                    selected[target.target_id] = target
            else:
                paths = set(dataset.data_paths)
                if not selected:
                    relevant = {t.target_id: t for i, t in token_targets.items() if i in match.scope_positions}
                    if len(relevant) == 1:
                        selected.update(relevant)
            matched_ids.add(rule.rule_id)
            targets.update(selected)
            if paths and not selected:
                pending.update(paths)
            else:
                for target in selected.values():
                    for path in paths:
                        self._add_requirement(obligations, target, path)

        if collision:
            return finish("ambiguous", "clarification", "ambiguous_asset", unresolved=collision)
        blocked = {self._inputs.datasets[self._rules[rid].dataset_id].action_id
                   for rid, reason in match_diagnostics.get("rule_reasons", {}).items()
                   if reason in {"negation_mismatch", "extra_predicate", "unmatched_content"}
                   and self._inputs.datasets[self._rules[rid].dataset_id].kind == "action"}
        # A different reviewed full-utterance variant may legitimately match.
        blocked -= {candidate.action_id for candidate in candidates.values()}
        if len(candidates) == 1 and not pending:
            kind = "consultation" if explicit.consultation is not None else "action"
            return finish("resolved", kind, confidence=1.0,
                          actions=tuple(candidates.values()) if kind == "action" else ())
        if self._adaptive is None:
            return finish("ambiguous" if candidates or pending else "unsupported", "clarification",
                          "adaptive_understanding_unavailable", actions=tuple(candidates.values()))

        allowed = {**mentioned_targets, **targets}
        if prior_intent is not None:
            for target in prior_intent.targets:
                try:
                    current = index.target(target.target_id)
                except ValueError:
                    continue  # A removed parent asset is not renewed authority.
                if current == target:
                    allowed[target.target_id] = target
        if self._default_collection_id is not None:
            target = index.target(self._default_collection_id)
            if target.kind != "collection":
                raise ValueError("default_scope_must_be_collection")
            allowed[target.target_id] = target
        schemas = tuple(JsonObject.from_value("nerdush.understanding-action/v1", {
            "action_id": a.action_id, "description": a.description,
            "schema_ref": a.input_schema, "input_schema": self._inputs.schemas[a.input_schema]})
            for a in sorted(self._inputs.actions.values(), key=lambda a: a.action_id) if a.nlp_enabled)
        current_targets = tuple(mentioned_targets[key] for key in sorted(mentioned_targets))
        follow_up_signals = _follow_up_signals(turn, analysis, prior_intent, current_targets)
        request = UnderstandingRequest(turn=turn, memory=memory, analysis=analysis, prior_intent=prior_intent,
            mentioned_targets=current_targets, follow_up_signals=follow_up_signals,
            candidates=tuple(candidates[k] for k in sorted(candidates)), normative_obligations=tuple(obligations),
            pending_data_paths=tuple(sorted(pending)), allowed_targets=tuple(allowed[k] for k in sorted(allowed)),
            action_schemas=schemas, ud_blocked_actions=tuple(sorted(blocked)),
            data_paths=tuple(sorted(self._inputs.paths)), explicit=explicit)
        used = True
        started = time.perf_counter()
        logger.debug("UNDERSTANDING_ADAPTIVE_START candidates=%s pending_paths=%s%s",
                     len(candidates), len(pending), request_context)
        if log_policy.understanding_details:
            logger.debug("UNDERSTANDING_ADAPTIVE_REQUEST details=%s%s", safe_diagnostic_payload({
                "candidate_action_ids": sorted({candidate.action_id for candidate in candidates.values()}),
                "pending_data_paths": sorted(pending),
                "allowed_target_ids": sorted(allowed),
                "blocked_action_ids": sorted(blocked),
                "mentioned_target_ids": [target.target_id for target in current_targets],
                "follow_up_signals": follow_up_signals,
                "registered_action_ids": sorted(
                    action.action_id for action in self._inputs.actions.values() if action.nlp_enabled),
                "registered_data_paths": sorted(self._inputs.paths),
                "prior_intent": prior_intent is not None,
            }), request_context)
        try:
            meaning = await asyncio.wait_for(self._adaptive.understand_request(request),
                                            timeout=self._settings.adaptive_timeout_seconds)
            meaning = AdaptiveMeaning.model_validate(meaning, strict=True)
            elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                       if log_policy.timings else "")
            logger.debug("UNDERSTANDING_ADAPTIVE_COMPLETE status=%s kind=%s confidence=%.6f%s%s",
                         meaning.status, meaning.kind, meaning.confidence, elapsed, request_context)
            if log_policy.understanding_details:
                logger.debug("UNDERSTANDING_ADAPTIVE_DECISION details=%s%s", safe_diagnostic_payload({
                    "status": meaning.status,
                    "kind": meaning.kind,
                    "confidence": meaning.confidence,
                    "action_ids": [action.action_id for action in meaning.actions],
                    "target_ids": meaning.target_ids,
                    "information_needs": [need.model_dump(mode="json")
                                          for need in meaning.information_needs],
                    "follow_up": meaning.follow_up,
                    "unresolved_mentions": (meaning.unresolved_mentions
                                             if log_policy.user_text else ()),
                    "consultation": meaning.consultation,
                    "output": meaning.output.model_dump(mode="json"),
                }), request_context)
            if meaning.status != "resolved" or meaning.confidence < self._settings.adaptive_confidence_floor:
                return finish("ambiguous" if meaning.status != "unsupported" else "unsupported", "clarification",
                              "adaptive_meaning_unresolved", source="adaptive", unresolved=meaning.unresolved_mentions)
            if not set(meaning.target_ids) <= allowed.keys():
                raise ValueError("adaptive_target_not_allowed")
            selected_targets = {key: allowed[key] for key in meaning.target_ids}
            if any(need.target_id not in selected_targets or need.data_path not in self._inputs.paths
                   for need in meaning.information_needs):
                raise ValueError("adaptive_evidence_not_registered_or_targeted")
            if not pending <= {need.data_path for need in meaning.information_needs}:
                raise ValueError("adaptive_dropped_pending_evidence")
            if meaning.follow_up != "standalone":
                if prior_intent is None:
                    raise ValueError("follow_up_without_parent")
                follow_up = FollowUp(mode=meaning.follow_up, parent_turn_id=prior_intent.turn_id,
                                     parent_intent_digest=prior_intent.fingerprint())
            else:
                follow_up = FollowUp(mode="standalone")
                if set(meaning.target_ids) - targets.keys() - mentioned_targets.keys() - {self._default_collection_id}:
                    raise ValueError("standalone_cannot_inherit_prior_targets")
            additions = list(obligations)
            resolved_actions = []
            for action_request in meaning.actions:
                action = self._inputs.actions.get(action_request.action_id)
                if action is None or not action.nlp_enabled or action_request.arguments.schema_ref != action.input_schema:
                    raise ValueError("adaptive_action_not_registered")
                if action.action_id in blocked:
                    raise ValueError("adaptive_cannot_override_ud_action_rejection")
                schema = self._inputs.schemas[action.input_schema]
                arguments = action_request.arguments.unpack()
                for name, prop in schema.get("properties", {}).items():
                    value = arguments.get(name)
                    matched = tuple(target for target in selected_targets.values()
                                    if value == target.target_id)
                    if matched:
                        if len(matched) != 1:
                            raise ValueError("adaptive_action_asset_not_canonical")
                        arguments[name] = target_value(prop, matched[0])
                validated = self._validate_payload(JsonObject.from_value(
                    action.input_schema, arguments))
                action_targets = {}
                for name, prop in schema.get("properties", {}).items():
                    compatible = bound_targets(prop, validated.model_dump(mode="json").get(name),
                                               tuple(selected_targets.values()))
                    if compatible is not None:
                        if len(compatible) != 1:
                            raise ValueError("adaptive_action_asset_not_canonical")
                        action_targets.update((t.target_id, t) for t in compatible)
                if not action_targets:
                    action_targets = {key: value for key, value in selected_targets.items() if value.kind == "collection"}
                if action.data_paths and not action_targets and self._default_collection_id is not None:
                    default = index.target(self._default_collection_id)
                    if default.kind != "collection":
                        raise ValueError("default_scope_must_be_collection")
                    if all(self._inputs.paths[path].scope == "collection" for path in action.data_paths):
                        action_targets[default.target_id] = default
                        selected_targets[default.target_id] = default
                if action.data_paths and not action_targets:
                    raise ValueError("adaptive_action_requires_evidence_scope")
                resolved_actions.append(ActionRequest(action_id=action.action_id,
                    arguments=JsonObject.from_value(action.input_schema, validated.model_dump(mode="json"))))
                for target in action_targets.values():
                    for path in action.data_paths:
                        self._add_requirement(additions, target, path)
            if meaning.kind == "conversation" and (obligations or pending or meaning.information_needs or explicit.consultation):
                raise ValueError("adaptive_cannot_downgrade_evidence_or_consultation")
            for need in meaning.information_needs:
                self._add_requirement(additions, selected_targets[need.target_id], need.data_path)
            obligations[:] = additions
            targets.update(selected_targets)
            pending.clear()
            kind = "consultation" if explicit.consultation is not None else meaning.kind
            return finish("resolved", kind, source="adaptive", confidence=meaning.confidence, objective=meaning.objective,
                actions=tuple(resolved_actions) if kind == "action" else (), follow_up=follow_up,
                chosen_output=explicit.output or meaning.output, consultation=meaning.consultation)
        except asyncio.TimeoutError as error:
            elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                       if log_policy.timings else "")
            logger.error("UNDERSTANDING_ADAPTIVE_FAILED code=timeout error_type=%s%s%s",
                         type(error).__name__, elapsed, request_context,
                         exc_info=log_policy.exception_tracebacks)
            return finish("failed", "clarification", "adaptive_understanding_timeout", source="adaptive")
        except Exception as error:
            elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                       if log_policy.timings else "")
            logger.error("UNDERSTANDING_ADAPTIVE_FAILED code=contract_violation error_type=%s details=%s%s%s",
                         type(error).__name__, _contract_failure_details(error), elapsed, request_context,
                         exc_info=log_policy.exception_tracebacks)
            return finish("failed", "clarification", "adaptive_contract_violation", source="adaptive")

    def _add_requirement(self, obligations, target, path):
        data_path = self._inputs.paths[path]
        if target.kind != data_path.scope:
            raise ValueError("evidence_target_scope_mismatch")
        age = self._inputs.freshness[data_path.freshness_policy_id].max_age_seconds
        key = EvidenceKey(target_id=target.target_id, data_path=path)
        existing = next((r for r in obligations if r.key == key), None)
        if existing is not None:
            replacement = existing.model_copy(update={"mandatory": True, "live": True,
                "max_age_seconds": min(age, existing.max_age_seconds) if existing.max_age_seconds else age})
            obligations[obligations.index(existing)] = replacement
        else:
            obligations.append(EvidenceRequirement(requirement_id="evidence:" + key.fingerprint(), key=key,
                                                    max_age_seconds=age))
