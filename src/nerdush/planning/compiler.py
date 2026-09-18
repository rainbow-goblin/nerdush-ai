"""Pure meaning-to-plan compilation. No clock, randomness, I/O, model or tool calls."""

from nerdush.contracts.base import digest
from nerdush.contracts.evidence import EvidenceKey, EvidenceRequirement
from nerdush.contracts.identity import Problem
from nerdush.contracts.input import TurnInput
from nerdush.contracts.intent import IntentResolution
from nerdush.contracts.invariants import check_plan
from nerdush.contracts.memory import MemorySnapshot
from nerdush.contracts.plan import PlanStep
from nerdush.contracts.planning import (
    CompiledTurnPlan, EvidenceAssignment, EvidencePlanningGap, ExecutionWave,
    PersistencePolicy, PlanningAuthority, PlanningCatalogPort, PlanningPolicy,
    RetrievalRequest, ValidationPolicy,
)
from nerdush.contracts.policy import KnowledgePolicy, ModelPolicy
from nerdush.contracts.understanding import SlotSemantics

from .bindings import acquisition_arguments
from .metadata import Metadata, PlanningConfigurationError


class PlanInputError(ValueError):
    """Corrupted/cross-turn snapshots; the caller must not execute a candidate."""


class _Blocked(ValueError):
    def __init__(self, code, related=(), denied=False):
        self.code, self.related, self.denied = code, tuple(sorted(set(related))), denied
        super().__init__(code)


class PlanCompiler:
    def __init__(self, catalog: PlanningCatalogPort, policy: PlanningPolicy):
        if catalog.fingerprint != catalog.manifest.summary.fingerprint():
            raise PlanningConfigurationError("catalog generation mismatch")
        self._catalog, self._policy = catalog, policy
        self._metadata = Metadata(catalog.manifest)
        self._metadata.validate_policy(policy)
        self._policies = {(p.engine, p.model.consultation_level): p for p in policy.engines}
        self._preferences = {p.data_path: p.collector_ids for p in policy.collector_preferences}

    def compile(self, turn: TurnInput, intent: IntentResolution, memory: MemorySnapshot,
                authority: PlanningAuthority) -> CompiledTurnPlan:
        self._check_input(turn, intent, memory, authority)
        required = list(intent.obligations)
        try:
            if not authority.valid_from <= turn.received_at < authority.expires_at:
                raise _Blocked("authority_expired_or_not_yet_valid", denied=True)
            if intent.status != "resolved" or intent.kind == "clarification":
                raise _Blocked("understanding_requires_clarification", (p.code for p in intent.problems))
            granted = {t.target_id: t for t in authority.targets}
            if any(granted.get(t.target_id) != t for t in intent.targets):
                raise _Blocked("target_outside_authority", (t.target_id for t in intent.targets), denied=True)
            engine = self._engine(intent)
            if engine not in authority.engines:
                raise _Blocked("engine_not_authorized", (engine,), denied=True)
            level = intent.requested_consultation
            if level is not None and level not in authority.consultation_levels:
                raise _Blocked("consultation_level_not_authorized", (level,), denied=True)
            config = self._policies[(engine, level)]
            if intent.output.language not in self._policy.supported_output_languages:
                raise _Blocked("unsupported_output_language", (intent.output.language,))
            if intent.output.schema_ref is not None and intent.output.schema_ref not in self._metadata.values["schemas"]:
                raise _Blocked("output_schema_not_registered", (intent.output.schema_ref,))
            if engine in {"conversation", "provenance"} and (required or intent.actions):
                raise _Blocked("non_executing_intent_has_execution_obligations")
            if engine != "action" and intent.actions:
                raise _Blocked("action_sequence_conflicts_with_intent")
            owners, permitted = set(), set()
            actions = []
            for index, request in enumerate(intent.actions):
                if request.action_id not in self._metadata.values["actions"]:
                    raise _Blocked("action_not_registered", (request.action_id,))
                action = self._metadata.get("actions", request.action_id)
                if request.arguments.schema_ref != action.input_schema:
                    raise _Blocked("action_input_schema_mismatch", (action.action_id,))
                try:
                    validated = self._catalog.validate_payload(request.arguments)
                except (ValueError, KeyError):
                    raise _Blocked("invalid_action_arguments", (action.action_id,)) from None
                targets = self._action_targets(action, validated.model_dump(mode="json"), intent.targets)
                add_owners, add_tools = self._authorize("actions", action.action_id, engine, authority)
                owners.update(add_owners)
                permitted.update(add_tools)
                for target in targets:
                    for path_id in action.data_paths:
                        self._require(required, target, path_id, mandatory=True)
                actions.append((f"action:{index}", request, targets, action))
            for rule in sorted(self._policy.baselines, key=lambda r: r.rule_id):
                if engine in rule.engines:
                    for target in intent.targets:
                        if (target.entity_type, target.kind) == (rule.entity_type, rule.target_kind):
                            for path_id in rule.data_paths:
                                self._require(required, target, path_id, mandatory=rule.mandatory)
            by_target = {t.target_id: t for t in intent.targets}
            for requirement in required:
                path_id = requirement.key.data_path
                if path_id not in self._metadata.values["data_paths"]:
                    raise _Blocked("evidence_path_not_registered", (path_id,))
                path = self._metadata.get("data_paths", path_id)
                if by_target[requirement.key.target_id].kind != path.scope:
                    raise _Blocked("evidence_target_scope_mismatch", (requirement.requirement_id,))
                self._authorize_owner(self._metadata.owners["data_paths"][path_id], engine, authority)
                owners.add(self._metadata.owners["data_paths"][path_id])
            if engine == "evidence_query" and not required:
                raise _Blocked("query_has_no_evidence_contract")
            if config.baseline == "per_target":
                missing = [t.target_id for t in intent.targets if not any(
                    r.key.target_id == t.target_id and r.mandatory and r.live for r in required)]
                if missing:
                    raise _Blocked("missing_target_baseline", missing)
            assignments, gaps, collections = [], [], {}
            for requirement in sorted(required, key=lambda r: r.requirement_id):
                # A declared action owns its evidence; do not prefetch it again.
                # This assigns responsibility, not successful coverage. The
                # executor must later provide the exact target/path/window.
                providers = [(sid, action) for sid, _, targets, action in actions
                             if requirement.key.target_id in {t.target_id for t in targets}
                             and requirement.key.data_path in action.data_paths]
                if providers:
                    sid, action = providers[0]  # User action sequence is authoritative.
                    assignments.append(EvidenceAssignment(requirement_id=requirement.requirement_id,
                        step_id=sid, provider_kind="action", provider_id=action.action_id))
                    continue
                try:
                    collector, args, add_owners, add_tools = self._collector(
                        requirement, by_target[requirement.key.target_id], turn, intent, engine, authority)
                except _Blocked as exc:
                    if requirement.mandatory:
                        raise
                    gaps.append(EvidencePlanningGap(requirement_id=requirement.requirement_id,
                        problem=Problem(code=exc.code, message=exc.code.replace("_", " "), related_ids=exc.related)))
                    continue
                owners.update(add_owners)
                permitted.update(add_tools)
                material = [collector.tool_id, args.fingerprint(), requirement.key.target_id,
                            requirement.key.window.model_dump(mode="json") if requirement.key.window else None]
                sid = "collect:" + digest(material)
                current = collections.setdefault(sid, {"tool": collector.tool_id, "args": args,
                    "target": requirement.key.target_id, "requirements": [], "mandatory": False})
                current["requirements"].append(requirement.requirement_id)
                current["mandatory"] |= requirement.mandatory
                assignments.append(EvidenceAssignment(requirement_id=requirement.requirement_id,
                    step_id=sid, provider_kind="collector", provider_id=collector.collector_id))
            steps = [PlanStep(step_id=sid, operation="tool", binding_id=value["tool"], arguments=value["args"],
                     target_ids=(value["target"],), requirement_ids=tuple(sorted(value["requirements"])),
                     mandatory=value["mandatory"]) for sid, value in sorted(collections.items())]
            prerequisites = tuple(s.step_id for s in steps if s.mandatory)
            previous = None
            for sid, request, targets, action in actions:
                dependencies = prerequisites + ((previous,) if previous else ())
                steps.append(PlanStep(step_id=sid, operation="action", binding_id=action.action_id,
                    arguments=request.arguments, depends_on=dependencies,
                    target_ids=tuple(t.target_id for t in targets),
                    requirement_ids=tuple(a.requirement_id for a in assignments if a.step_id == sid)))
                previous = sid
            for tool_id in config.model.allowed_tools:
                add_owners, add_tools = self._authorize("tools", tool_id, engine, authority)
                owners.update(add_owners)
                permitted.update(add_tools)
            retrievals = []
            for source_id in config.knowledge.sources:
                source = self._metadata.get("rag_collections", source_id)
                add_owners, _ = self._authorize("rag_collections", source_id, engine, authority)
                owners.update(add_owners)
                try:
                    args = acquisition_arguments(self._metadata, self._catalog.validate_payload,
                                                  source.input_schema, turn, intent)
                except (ValueError, KeyError):
                    raise _Blocked("retrieval_argument_binding_failed", (source_id,)) from None
                retrievals.append(RetrievalRequest(request_id="retrieve:" + digest([source_id, args.fingerprint()]),
                    source_id=source_id, arguments=args, mandatory=config.knowledge.mode == "required",
                    authority=source.authority))
            # Structured output metadata is a capability contribution too.
            if intent.output.schema_ref is not None:
                owner = self._metadata.owners["schemas"][intent.output.schema_ref]
                self._authorize_owner(owner, engine, authority)
                owners.add(owner)
            mutations = tuple(sorted(t for t in permitted if self._metadata.get("tools", t).effect == "mutate"))
            payload = dict(self._common(turn, intent, authority), decision="ready", engine=engine,
                capability_ids=tuple(sorted(owners)), steps=tuple(steps), evidence=tuple(sorted(required, key=lambda r: r.requirement_id)),
                permitted_tools=tuple(sorted(permitted)), mutating_tools=mutations, approval_required=bool(mutations),
                allow_partial=config.allow_partial, model=config.model, knowledge=config.knowledge,
                limits=config.limits, assignments=tuple(assignments), optional_gaps=tuple(gaps),
                retrievals=tuple(retrievals), waves=self._waves(steps, retrievals),
                model_evidence_gate=("not_required" if not any(r.mandatory for r in required)
                                     else "disclosed_partial" if config.allow_partial else "complete"),
                validation=ValidationPolicy(partial="disclose" if config.allow_partial else "reject"))
            plan = self._seal(payload)
        except _Blocked as exc:
            config = self._policies[("clarification", None)]
            payload = dict(self._common(turn, intent, authority), decision="denied" if exc.denied else "clarification",
                engine="clarification", model=ModelPolicy(mode="forbidden"), knowledge=KnowledgePolicy(),
                limits=config.limits, model_evidence_gate="not_required", validation=ValidationPolicy(partial="reject"),
                suspended_evidence=tuple(sorted(required, key=lambda r: r.requirement_id)),
                suspended_actions=intent.actions,
                problems=(Problem(code=exc.code, message=exc.code.replace("_", " "), related_ids=exc.related),))
            plan = self._seal(payload)
        check_plan(turn, intent, self._catalog.manifest.summary, self._policy, plan)
        return plan

    def _check_input(self, turn, intent, memory, authority):
        if (intent.turn_id, intent.scope, intent.input_digest) != (turn.turn_id, turn.scope, turn.fingerprint()):
            raise PlanInputError("intent_input_mismatch")
        if turn.catalog_digest != self._catalog.fingerprint or authority.catalog_digest != turn.catalog_digest:
            raise PlanInputError("catalog_generation_mismatch")
        if memory.scope != turn.scope or memory.fingerprint() != turn.memory_snapshot_digest:
            raise PlanInputError("memory_snapshot_mismatch")
        if (authority.scope, authority.actor_id) != (turn.scope, turn.actor_id):
            raise PlanInputError("authority_scope_or_actor_mismatch")
        if intent.follow_up.mode != "standalone" and (
                not memory.turns or intent.follow_up.parent_turn_id != memory.turns[-1].turn_id):
            raise PlanInputError("follow_up_parent_not_current")
        if len({r.key for r in intent.obligations}) != len(intent.obligations):
            raise PlanInputError("duplicate_evidence_keys")

    def _engine(self, intent):
        if intent.requested_consultation is not None:
            if intent.kind not in {"consultation", "query", "investigation"}:
                raise _Blocked("consultation_conflicts_with_intent")
            return "consultation"
        if intent.kind == "consultation":
            raise _Blocked("consultation_level_missing")
        return {"query": "evidence_query"}.get(intent.kind, intent.kind)

    def _authorize_owner(self, owner, engine, authority):
        if owner not in authority.capability_ids:
            raise _Blocked("capability_not_authorized", (owner,), denied=True)
        if engine not in self._metadata.capabilities[owner].engines:
            raise _Blocked("capability_engine_not_supported", (owner, engine))

    def _authorize(self, category, identifier, engine, authority):
        owners, tools, permissions = self._metadata.closure(category, identifier)
        for owner in sorted(owners):
            self._authorize_owner(owner, engine, authority)
        if not permissions <= set(authority.permission_ids):
            raise _Blocked("permission_denied", permissions - set(authority.permission_ids), denied=True)
        mutations = [t for t in tools if self._metadata.get("tools", t).effect == "mutate"]
        if mutations and not (self._policy.allow_mutations and authority.allow_mutations):
            raise _Blocked("mutation_not_authorized", mutations, denied=True)
        return owners, tools

    def _action_targets(self, action, values, targets):
        found = {}
        for name, prop in self._metadata.schema(action.input_schema).get("properties", {}).items():
            annotation = prop.get("x-nerdush-slot")
            if annotation is None:
                continue
            semantics = SlotSemantics.model_validate(annotation, strict=True)
            if semantics.kind == "text" or values.get(name) is None:
                continue
            kind = "collection" if semantics.kind == "asset_selector" else "entity"
            matches = [t for t in targets if t.kind == kind and t.canonical_name == values[name]
                       and (semantics.entity_type is None or t.entity_type == semantics.entity_type)]
            if len(matches) != 1:
                raise _Blocked("action_target_not_canonical", (action.action_id, name))
            found[matches[0].target_id] = matches[0]
        if not found and action.data_paths:
            kinds = {self._metadata.get("data_paths", p).scope for p in action.data_paths}
            matches = [t for t in targets if t.kind in kinds]
            if len(matches) != 1:
                raise _Blocked("action_scope_ambiguous", (action.action_id,))
            found[matches[0].target_id] = matches[0]
        return tuple(found[k] for k in sorted(found))

    def _require(self, requirements, target, path_id, mandatory):
        path = self._metadata.get("data_paths", path_id)
        if path.scope != target.kind:
            raise _Blocked("evidence_target_scope_mismatch", (target.target_id, path_id))
        age = self._metadata.get("freshness", path.freshness_policy_id).max_age_seconds
        # A registered baseline has no implicit time window. Existing temporal
        # requirements remain separate; neither key may replace the other.
        key = EvidenceKey(target_id=target.target_id, data_path=path_id)
        prior = next((r for r in requirements if r.key == key), None)
        if prior:
            update = {"mandatory": mandatory or prior.mandatory, "live": True,
                      "max_age_seconds": min(age, prior.max_age_seconds) if prior.max_age_seconds else age,
                      "acceptable_statuses": tuple(s for s in prior.acceptable_statuses if s == "present")}
            if not update["acceptable_statuses"]:
                raise _Blocked("incompatible_evidence_status_contract", (prior.requirement_id,))
            requirements[requirements.index(prior)] = prior.model_copy(update=update)
        else:
            requirements.append(EvidenceRequirement(requirement_id="evidence:" + key.fingerprint(),
                key=key, mandatory=mandatory, max_age_seconds=age))

    def _collector(self, requirement, target, turn, intent, engine, authority):
        path = requirement.key.data_path
        candidates, failures = {}, []
        for collector in sorted(self._metadata.values["collectors"].values(), key=lambda c: c.collector_id):
            if path not in collector.data_paths:
                continue
            try:
                owners, tools = self._authorize("collectors", collector.collector_id, engine, authority)
            except _Blocked as exc:
                failures.append(exc)
                continue
            tool = self._metadata.get("tools", collector.tool_id)
            try:
                args = acquisition_arguments(self._metadata, self._catalog.validate_payload, tool.input_schema,
                    turn, intent, target, requirement.key.window)
                candidates[collector.collector_id] = (collector, args, owners, tools)
            except (ValueError, KeyError):
                failures.append(_Blocked("collector_argument_binding_failed", (collector.collector_id,)))
        if path in self._preferences:
            for identifier in self._preferences[path]:
                if identifier in candidates:
                    return candidates[identifier]
            raise _Blocked("preferred_collector_unavailable", (path,), denied=bool(failures) and all(f.denied for f in failures))
        if len(candidates) == 1:
            return next(iter(candidates.values()))
        if not candidates:
            if failures:
                raise failures[0]
            raise _Blocked("evidence_provider_missing", (path,))
        raise _Blocked("evidence_provider_ambiguous", tuple(candidates))

    def _common(self, turn, intent, authority):
        return dict(turn_id=turn.turn_id, scope=turn.scope, input_digest=turn.fingerprint(),
            memory_snapshot_digest=turn.memory_snapshot_digest, intent_digest=intent.fingerprint(),
            catalog_digest=self._catalog.fingerprint, policy_digest=self._policy.fingerprint(),
            authority_digest=authority.fingerprint(), authority_valid_until=authority.expires_at,
            actor_id=authority.actor_id, targets=intent.targets, output=intent.output,
            requested_consultation=intent.requested_consultation, persistence=PersistencePolicy())

    @staticmethod
    def _seal(payload):
        candidate = CompiledTurnPlan(plan_id="unsealed", **payload)
        material = candidate.model_dump(mode="json", exclude={"plan_id"})
        return candidate.model_copy(update={"plan_id": "plan:" + digest(material)})

    @staticmethod
    def _waves(steps, retrievals):
        levels, waves = {}, {}
        for step in steps:
            level = max((levels[d] + 1 for d in step.depends_on), default=0)
            levels[step.step_id] = level
            waves.setdefault(level, []).append(step.step_id)
        if retrievals:
            waves.setdefault(0, [])
        return tuple(ExecutionWave(index=index, step_ids=tuple(waves[index]),
            retrieval_ids=tuple(r.request_id for r in retrievals) if index == 0 else ()) for index in sorted(waves))
