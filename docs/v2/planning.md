# Nerdush AI V2 — PlanCompiler

Status: Stage 5 implementation on `v2-rebuild`. This is an executable, pure
planning component, not a running bot or an execution engine.

## 1. Responsibility and boundaries

`PlanCompiler` converts resolved meaning and explicit authority into a portable
execution contract. It does not understand text again, choose a fallback LLM,
invoke Action DSL, collect infrastructure data, retrieve documents, build a
prompt, persist a turn, or deliver a response. These operations remain with
their owners in the architecture.

The separation fixes a specific class of routing mistakes: successful NLP,
conversation fallback, tool visibility and model selection cannot each invent
their own execution route. Understanding supplies meaning; one compiler grants
the scope and permissions of the eventual execution.

| Location | Responsibility |
|---|---|
| `src/nerdush/planning/compiler.py` | Deterministic engine selection, evidence obligations, acquisition assignments, authorization, dependencies and plan identity. |
| `src/nerdush/planning/metadata.py` | Read-only catalog projection, nested resource ownership/permission closure, policy and schema-annotation validation. No handler lookup. |
| `src/nerdush/planning/bindings.py` | Acquisition argument construction from explicit schema metadata and canonical targets/windows. |
| `src/nerdush/contracts/planning.py` | Planning policy, actor grant snapshot, V2 plan, waves, assignments, validation/persistence policies and schema invariants. |
| `src/nerdush/contracts/invariants.py::check_plan` | Cross-phase binding to the exact input, intent, catalog and operator policy. |
| `src/nerdush/contracts/ports.py::PlanCompilerPort` | `compile(turn, intent, memory, authority) -> CompiledTurnPlan`. |
| `src/nerdush/app/planning.py` | Explicit policy-file loading and compiler construction. File I/O stays outside planning. |
| `config/v2/planning.json` | Nine explicit engine policy variants, including distinct E2/E3/E4 model-profile classes. |
| `tests/planning/` | Hermetic golden, authorization, extension and persisted-contract regression tests. |

The planning package imports only shared contracts and its own implementation.
It receives a `PlanningCatalogPort` exposing immutable metadata, its generation
fingerprint and registered schema validation. The port exposes no handler
invocation. Registered schema validators are trusted application code and must
be pure; this interface is not a Python security sandbox.

## 2. Inputs, identity and failure categories

A compiler instance is bound to one immutable Runtime Catalog generation and
one `PlanningPolicy`. Its constructor validates the policy's catalog references,
baseline scopes, collector preferences, model tool visibility, required RAG
authority and `x-nerdush-bind` / `x-nerdush-slot` annotations.

Every compilation receives:

| Input | Binding checked |
|---|---|
| `TurnInput` | Current turn/scope/actor, original text, intake memory and catalog digests. |
| `IntentResolution` | Exact turn/scope/input digest; canonical targets, action sequence, evidence obligations, output and explicit consultation level. |
| `MemorySnapshot` | Exact scope and intake fingerprint. A follow-up must identify its latest canonical turn. |
| `PlanningAuthority` | Trusted actor/scope/catalog grant, validity interval, permitted capabilities, permission IDs, engines, consultation levels and complete canonical target records. |

An authority target must equal the entire `TargetRef`, including canonical
identity and a collection's selector. Matching only an ID is insufficient.
The grant is supplied by trusted intake; it is neither model output nor a
mutation approval. The compiler does not query an identity registry or grant
store. Parent-intent semantic validation belongs to Stage 4; this stage checks
that the referenced parent turn is still the current memory parent.

Failures are distinct:

- `PlanningConfigurationError`: invalid operator/catalog metadata. Fail
  composition; do not ask the user to repair application configuration.
- `PlanInputError`: inconsistent intake/intent/memory/authority snapshots or
  duplicate evidence keys. Reject this compilation; do not execute a candidate.
- A valid `CompiledTurnPlan` with `decision="clarification"`: missing or
  contradictory meaning, unsupported requested output, unavailable/ambiguous
  acquisition, or an unrepresentable acquisition argument.
- A valid plan with `decision="denied"`: insufficient target/capability/tool/
  engine/consultation/mutation authority, or a grant outside its validity interval.

Both non-ready decisions use `engine="clarification"` and preserve original
targets/output, requested consultation and suspended obligations/actions. They
carry a structured problem, no execution steps or tool authority, a forbidden
model policy and disabled knowledge acquisition. They do not become a
tool-enabled conversation fallback. A later composer must distinguish an
authorization denial from a question that the user can resolve.

There is no clock read: grant validity is checked against `turn.received_at`.
The plan carries `authority_valid_until`, actor ID and authority digest. A
future executor must recheck expiry and current authorization immediately before
effects. A serializable plan and digest are not credentials, signatures, or an
approval to perform a mutation.

## 3. Exact compilation sequence

1. Check input, intent, catalog, memory, actor and follow-up bindings. Retain
   the original evidence obligations in a working set.
2. Check the grant's interval. Pause unresolved understanding. Validate every
   canonical target against the grant.
3. Select one engine from the table below. Check engine and consultation-level
   authority. Select its exact operator-policy variant.
4. Check requested language and structured-output schema. Reject contradictory
   conversation/provenance execution obligations or a non-action intent that
   still contains action requests.
5. Validate each requested action ID and its concrete argument schema. Resolve
   identity-bearing action slots against the intent's canonical targets.
   Stage 7 shares this resolution with the DSL: explicit identity bindings
   (`target_id`, `canonical_name`, `selector`) are honored, with canonical-name
   matching as the default for identity slots without an explicit binding.
   Collect nested action/tool/function/schema/handler ownership and permissions.
   Add the action's declared data-path obligations for its scoped targets.
6. Apply matching policy baseline rules by engine, entity type and target kind.
   Merge only the exact target/path/window key; strengthen existing requirements
   without weakening or replacing user/UD obligations.
7. Validate path registration, entity/collection scope and owning capability.
   An evidence query needs evidence. A `per_target` policy requires mandatory
   live evidence for every selected target.
8. Assign acquisition responsibility. A requested action owns matching declared
   paths on its scoped targets. Other requirements select an authorized,
   bindable registered collector. Mandatory acquisition failures pause the whole
   plan. Optional collector failures remain explicit gaps.
9. Deduplicate collector calls by tool, canonical validated arguments, target
   and time window. Different paths may share one collection call; different
   targets or windows cannot collapse into one another.
10. Build collector steps and ordered root action steps. Preserve the user's
    action sequence and original action arguments. Actions depend on mandatory
    external collectors and the previous action. An Action DSL recipe remains
    an opaque catalog-bound step; it is not executed or reimplemented here.
11. Authorize the exact configured model-tool surface and its internal closure.
    Construct typed RAG requests separately from live-evidence assignments.
    Include the owning capability of a requested structured-output schema.
12. Record mutation effects, approval gate, engine/model/knowledge/output/limit
    policies, acquisition waves, validation and persistence rules. Seal a
    content-derived plan ID and call `check_plan` before returning.

## 4. Engine selection

| Meaning | Result | Conditions |
|---|---|---|
| Unresolved status or explicit clarification | Non-ready clarification plan | Obligations are suspended, not discarded. |
| `conversation` | `conversation` | No live evidence obligations or actions; no infrastructure tools. Explicit optional/required knowledge can be configured separately. |
| `action` | `action` | Exact registered action sequence with schema-valid, canonical slots; deterministic model-forbidden policy. |
| `query` | `evidence_query` | Evidence contract exists; target baselines are fulfilled by planned acquisition. |
| `investigation` | `investigation` | Its policy controls baseline, model calls and any explicitly visible high-level tools. |
| `query`, `investigation`, or `consultation` with E2/E3/E4 | `consultation` at that exact level | Level is granted and has an explicit policy; no downgrade or default level. |
| `consultation` without a level | Non-ready clarification plan | `consultation_level_missing`. |
| E2/E3/E4 attached to an incompatible kind, including `action` | Non-ready clarification plan | `consultation_conflicts_with_intent`; compiler does not reinterpret the action. |
| `provenance` | `provenance` | No live steps/evidence/tools; deterministic model-forbidden policy. |

Model profiles are symbolic execution policy classes, not provider model IDs.
Provider binding and failover belong to the later model layer. There is no
route-specific conditional on a monitoring action, data path, hostname or domain
in the compiler.

## 5. Evidence, Action DSL and collection

The unit of evidence remains `EvidenceKey(target_id, data_path, window)`.
Baseline rules declare paths and whether they are mandatory. Catalog freshness
supplies a maximum age. A matching existing requirement may become mandatory,
live, fresher, or restricted to `present`; it cannot become optional, change
target/window, extend an existing freshness budget, or broaden acceptable
statuses. An incompatible status contract pauses planning explicitly.

Baseline keys have no implicit historical window. A historical user requirement
is preserved separately from a current baseline. Collection argument binding
must be able to represent the complete requested window.

`EvidenceAssignment` means **who must supply evidence**, not that evidence was
collected or that coverage is complete. Action-declared data paths use the
action's eventual result; a separate duplicate prefetch is not added. If two
requested actions can supply the same key, the first action in the preserved
user sequence owns that requirement; both requested actions remain in the plan.
If an action cannot actually supply its assigned target/path/window, subsequent
execution/coverage validation must reject completion. A declaration alone is
never a freshness or provenance claim.

Collector selection considers providers of the registered path, their entire
permission/capability closure, and typed binding feasibility. With an explicit
preference list, the first eligible listed provider wins. Without one, exactly
one eligible provider is required. A newly registered alternative cannot
silently change existing selection. A preferred list that has no eligible
provider does not fall through to an unlisted provider.

Optional collector failures remain in `optional_gaps`, with their original
requirements retained in `evidence`. They are not success or false absence.
Unregistered paths and unauthorized path ownership are structural/authority
failures and pause the plan even if the original requirement was optional.

The model gate is `complete` when mandatory evidence is required. An explicitly
permitted partial-result policy changes it to `disclosed_partial`; the mandatory
requirements stay intact. No mandatory requirements gives `not_required`.
This is an instruction to the future executor/validator, not permission for an
LLM to decide whether the evidence was collected.

Raw acquisition has no row cap or total-call cap derived from model context.
One regression plans all 328 targets with `max_tool_calls=0`. `max_concurrency`
and deadlines are operational controls; they do not authorize dropping targets.
Model call/output/tool-proposal budgets apply at the model boundary. Raw
retention, aggregation and model projection remain separate later mechanisms.

## 6. Argument bindings and extensions

Schemas declare top-level acquisition field annotations. For example:

```json
{
  "target": {"type": "string", "x-nerdush-bind": {"source": "canonical_name"}},
  "window": {"x-nerdush-bind": {"source": "window", "omit_if_missing": true}}
}
```

| Binding source | Value |
|---|---|
| `target_id`, `canonical_name`, `entity_type` | Exact selected canonical target field. |
| `selector` | Detached typed collection selector payload. |
| `window`, `window_start`, `window_end` | Exact requested UTC window or boundary. |
| `language`, `objective` | Intent output language or objective. |
| `scope` | Intake tenant/thread/session scope. |

Omission is explicit through `omit_if_missing`. Unannotated fields receive only
their registered schema defaults; required unbound fields fail validation. The
actual registered strict schema validates and normalizes the result. There are
no field-name guesses, evaluated expressions, text regexes or extra NLP passes.

A collector needs an identity binding. Collection scope requires a canonical
collection ID or typed selector, not merely a display name. A window needs the
whole window binding or both boundaries; it is never silently ignored.

Action identity fields use Stage 4's `x-nerdush-slot` metadata. Their values
must match a canonical intent target and declared type. With no identity-bearing
slots, an action that declares data paths must have one unambiguous compatible
target. Multi-target actions should declare explicit roles, as in the comparison
fixture; their left/right order is not inferred from a set of mentioned hosts.

To extend planning: register a capability and its schemas, paths, collectors,
recipes and permissions; declare argument/slot semantics; add any baseline and
provider preferences to operator policy; grant the capability to authorized
actors. Add regression cases. No top-level graph node or central domain branch
is required. Cross-capability schemas and nested handler owners participate in
the selected capability closure.

## 7. Knowledge/RAG, model tools and mutations

RAG requests carry source ID, typed arguments, mandatory status and declared
authority. They are scheduled in wave zero alongside independent collection
and remain separate from live-evidence steps. This allows a conversation to
retrieve documentation without granting infrastructure tools.

`required` knowledge cannot use a `style_only` source. Knowledge never satisfies
live evidence. Unknown sources, insufficient source permission, or impossible
argument binding pause the plan, including when retrieval was configured as
optional: optionality covers a later retrieval outcome, not bypassing authority
or invalid configuration. Actual retrieval, ranking and source-result validation
are not implemented in this stage.

Only `ModelPolicy.allowed_tools` become model-visible, and each must be
catalog-visible for the selected engine. `permitted_tools` additionally includes
hidden internal dependencies; that larger closure is not sent to the model.
A high-level tool can wrap collectors while exposing only itself.

Any nested mutation requires both operator `allow_mutations` and the actor's
mutation authority plus all declared permission IDs. Even when allowed, the
resulting plan has `approval_required=true` and the exact mutation closure.
Granting access to an engine is not HITL approval. Single-use approval claims
and last-moment authorization are future execution responsibilities.

## 8. Portable plan and execution waves

The new wire roots are:

- `nerdush.planning-policy/v1` — complete typed operator configuration.
- `nerdush.planning-authority/v1` — scoped trusted grant snapshot.
- `nerdush.turn-plan/v2` — `CompiledTurnPlan`, extending the logical fields of
  the still-decodable, unchanged `TurnPlan` V1 wire contract.

All previous 23 schema fingerprints are unchanged. There is no implicit V2-plan
downgrade. `check_plan` accepts typed planning policy; only a V2 plan can
strengthen a prior obligation, with explicit no-weakening checks. V1 retains
its original exact-obligation rule.

A plan binds input, intent, memory, catalog, operator policy and authority
digests. `plan_id` is `plan:` plus SHA-256 of the canonical plan excluding that
ID. Repeating the same inputs produces the same wire artifact; original array
order remains meaningful. Metadata sets used for planning are sorted before
serialization. No random ID, current-time lookup or hidden mutable registry
participates.

Every step/retrieval belongs to exactly one contiguous wave. Dependencies must
be in earlier waves. Independent collectors and retrievals share wave zero;
root actions retain the requested sequence. Waves express scheduling readiness,
not a request to exceed resource lanes or concurrency limits. Internal Action
DSL dependencies remain in the generation-pinned catalog.

The plan records common validation policy: exact target/path/window coverage,
freshness at completion, requested output shape, raw provenance and explicit
partial disclosure. Persistence policy commits only original user text plus a
validated answer, appends canonical history, keeps failed attempts out of that
history and separates delivery state. These policies preserve the future L1/L2/L3
and stable-prefix design; this stage does not implement its storage or prompt
assembly.

## 9. Configuration and delivery limits

`config/v2/planning.json` is an explicit initial policy scaffold. It supports
en/es/he/pt/ru, defaults mutations and RAG to disabled, permits no model tools,
and defines separate engine/profile/budget variants. Its baseline and collector
preference lists are intentionally empty until domain capabilities are migrated.
Consequently, an infrastructure intent without sufficient explicit obligations
pauses for missing baseline/evidence; the compiler does not fabricate monitoring
paths. Tests inject synthetic registered paths and baseline policy.

The six monitoring-family golden cases use inert schema-valid recipes. They
prove generic planning behavior, scope and assignment; they do not establish
live monitoring execution or V1 feature parity. The comparison recipe in the
fixture is metadata for two roles, not a delivered comparison renderer.

Stage 5 did not include a graph. Stage 6 now connects this compiler to the
[common lifecycle](lifecycle.md). Stage 7 connects real [engines and Action DSL](engines.md).
Live collectors, provider bindings, memory transactions, RAG adapters and runtime
switching remain later stages. They must consume the plan and enforce its policies. Current
V1 tests and the development container remain independent.

Run the fast checks from the repository root:

```sh
python3 scripts/check_architecture.py
PYTHONPATH=src python3 -W error -m unittest discover -s tests -p 'test_*.py' -v
PYTHONPATH=src python3 scripts/contract_schemas.py --check
python3 -m compileall -q src scripts tests
```

See [stage-5-report.md](stage-5-report.md) for the historical planning verification;
[stage-7-report.md](stage-7-report.md) records the current stop before Stage 8.
