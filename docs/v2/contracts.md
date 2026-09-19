# Nerdush AI V2 — canonical contracts

Status: canonical contracts through Stage 12; not a running V2 system.
Source root: `src/nerdush/contracts/`. Development branch: `v2-rebuild`.
V1 reference: `main@2a56669c17af5a564d0c2936225c3f5112d9affc`.

## 1. What this stage establishes

Stages exchange provider-neutral, immutable values rather than mutable graph
state dictionaries. Understanding describes meaning. A plan grants execution
authority. Execution reports observations. Validation accepts an exact draft.
Persistence commits a canonical pair. Delivery reports its own acknowledged,
failed or unknown state. None of these facts is inferred from a route name.

Stage 2 established 20 versioned root contracts, nested value types, nine
`Protocol` ports and pure cross-phase checks. Stage 3 adds the full
`RuntimeCatalogManifest` (`nerdush.runtime-catalog/v2`), bringing the root total
to 21 without changing the original 20 schema fingerprints. The original
`RuntimeCatalogSnapshot` remains its derived planning projection; it is not
a second executable registry. See [runtime-catalog.md](runtime-catalog.md).
Stage 4 adds `AdaptiveMeaning` and `CompiledUnderstandingCatalog` (23 roots).
Stage 5 adds typed `PlanningPolicy`, trusted `PlanningAuthority`, and
`CompiledTurnPlan` (`nerdush.turn-plan/v2`): 26 roots, with all prior 23 schema
fingerprints unchanged. The V1 plan contract remains explicitly decodable.
Stage 6 adds nine lifecycle roots (35 total) without changing any of the previous
26 schema fingerprints. LangGraph types remain private to the `turn` owner.
Stage 7 adds nine engine/acquisition/action roots (44 total), preserving all
35 earlier schema fingerprints. No graph or SDK types enter those contracts.
Stage 8 adds eight acquisition/storage roots (52 total) and preserves all 44
earlier schema fingerprints. See [acquisition.md](acquisition.md) for these
contracts and their concrete adapter implementations.
Stage 9 adds nine composition/model/validation roots (61 total) and preserves
all 52 earlier schema fingerprints. `composition.py` defines `CompositionPolicy`,
`AnswerMaterial`, `AnswerDocument`, `SemanticReview`, `ModelTask`, `ModelRun`,
`CompositionReceipt`, `OutcomeValidationRequest` and `OutcomeValidationResponse`.
The graph's `ValidationPort` is now asynchronous and reports model usage. This is
a deliberate pre-release Python port replacement, not a changed existing wire schema.
See [composition.md](composition.md) for behavior and extension points.
The protocol bodies have no implementation.
No bot entry point imports this tree yet. The existing V1 runtime is unchanged.

These contracts encode the approved architecture. Stanza understanding and the
pure PlanCompiler are implemented in their separate owners, described in
[understanding.md](understanding.md) and [planning.md](planning.md). Model/provider
selection, tool execution, semantic answer checking, persistence transactions
and retries are not implemented by these values.

## 2. Value and wire rules

Implementation: [`base.py`](../../src/nerdush/contracts/base.py),
[`codec.py`](../../src/nerdush/contracts/codec.py).

- Fields are frozen. Collections are tuples; nested values are frozen models.
  Strict validation rejects unknown fields, numeric strings, booleans used as
  integer budgets, non-finite numbers, blank required text and naive timestamps.
- User text is preserved, not silently stripped. Timestamps normalize to UTC.
- `model_copy(update=...)` reconstructs and revalidates the entire value;
  unvalidated `model_construct` is forbidden.
- Extensible domain arguments use `JsonObject(schema_ref, encoded)`. The
  payload is immutable canonical JSON **text** on the wire, not a mutable map.
  `unpack()` returns a detached object. This keeps domain slots extensible
  without introducing an untyped control-plane dictionary.
- `encode` and `decode` are the supported wire boundary. An explicit root
  `schema_id` is required; unknown versions, duplicate JSON keys and non-finite
  JSON numbers fail closed. Dispatch is a closed type registry, not imports
  derived from input strings.
- Canonical JSON sorts object keys, preserves array order and Unicode, and
  excludes insignificant whitespace. Fingerprints are SHA-256 over UTF-8
  canonical JSON, including the root schema identifier. They are equality and
  integrity bindings, **not signatures or authorization credentials**.
- `/v1` means the first revision of this V2 contract, not the legacy application.
  Unsupported versions do not silently fall back to older schemas.

Domain payload contents are not validated merely because their `schema_ref`
exists. The Runtime Catalog resolves and validates concrete registered schemas;
the PlanCompiler uses that validation for action and acquisition arguments.
Stage 5 operator policy is the typed `PlanningPolicy`; cross-phase checks still
accept the earlier `JsonObject` policy snapshot for unchanged V1 plan fixtures.

Python is not a security sandbox: reflective mutation, hostile subclasses or
direct `object.__setattr__` are not supported interfaces. Wire encoding
revalidates values. The Stage 6 lifecycle calls the cross-phase checks;
constructing an object alone cannot prove that an adapter obeyed the plan.

## 3. Root contract inventory

The original 20 schemas below use the prefix `nerdush.` and suffix `/v1`.

| Schema | Python value / module | Meaning |
|---|---|---|
| `turn-input` | `TurnInput`, `input.py` | Normalized current user input, separate untrusted quotations, actor/channel/scope, idempotency key and intake snapshot digests. |
| `ud-analysis` | `UDAnalysis`, `linguistics.py` | One normalized UD document with input/analyzed-text bindings, parser revision and grammar schema. |
| `intent-resolution` | `IntentResolution`, `intent.py` | UD/adaptive/explicit meaning, resolution status, canonical targets, unresolved mentions, action slots, evidence obligations, follow-up parent, output and consultation request. |
| `runtime-catalog` | `RuntimeCatalogSnapshot`, `catalog.py` | Serializable capability declarations and linguistic catalog fingerprint, never live Python callables. |
| `turn-plan` | `TurnPlan`, `plan.py` | Engine, ordered steps/dependencies, exact scope and obligations, tool/model/knowledge permissions, output and operational limits. |
| `evidence-bundle` | `EvidenceBundle`, `evidence.py` | Exact requirement-to-observation bindings; completeness computed from data, never a writable success flag. |
| `memory-snapshot` | `MemorySnapshot`, `memory.py` | Canonical L1 transcript, frozen segment/L2 catalog identity, dynamic state and retrieved archive references. |
| `context-bundle` | `ContextBundle`, `context.py` | Separate live evidence, knowledge, memory and style channels. |
| `execution-result` | `ExecutionResult`, `execution.py` | Plan-bound step outcomes and context; failed/partial/clarification/cancelled outcomes are explicit. |
| `prompt-assembly` | `PromptAssembly`, `prompting.py` | Logical A–F layout, canonical history, authorized tool surface, candidate cache lineage and token budgets. |
| `answer-draft` | `AnswerDraft`, `outcome.py` | Candidate answer, outcome kind, language, evidence and attachment references. |
| `validation-result` | `ValidationResult`, `outcome.py` | Accepted/repair-required/rejected verdict bound to the exact plan, result and draft. |
| `validated-outcome` | `ValidatedOutcome`, `outcome.py` | An accepted draft plus its matching validation verdict. |
| `turn-commit` | `TurnCommit`, `persistence.py` | Current input and accepted outcome, with expected intake-memory fingerprint. |
| `persisted-turn` | `PersistedTurn`, `persistence.py` | Commit receipt, exact canonical pair, sequence number and derived/outbound outbox job IDs. |
| `delivery-state` | `DeliveryState`, `persistence.py` | Independent delivery identity, destination and per-part attempt/acknowledgement states. |
| `approval-grant` | `ApprovalGrant`, `persistence.py` | Actor/scope/plan-bound decision and validity interval; not a runtime single-use claim. |
| `tool-invocation` | `ToolInvocation`, `execution.py` | Plan-bound call, origin (`internal` or `model`), domain arguments and optional approval reference. |
| `tool-result` | `ToolResult`, `execution.py` | Invocation-bound outcome with distinct retained raw and model-projection references. |
| `model-output` | `ModelOutput`, `models.py` | Candidate text/structured data/tool proposals plus nullable usage metrics; proposals are not execution authority. |

Later additions:

| Schema ID | Python value / module | Meaning |
|---|---|---|
| `nerdush.runtime-catalog/v2` | `RuntimeCatalogManifest`, `runtime_catalog.py` | Full immutable resource metadata and its checked planning projection. |
| `nerdush.adaptive-meaning/v1` | `AdaptiveMeaning`, `understanding.py` | Tool-free structured understanding candidate. |
| `nerdush.compiled-understanding/v1` | `CompiledUnderstandingCatalog`, `understanding.py` | Versioned compiled UD action/evidence rules with input/model bindings. |
| `nerdush.planning-policy/v1` | `PlanningPolicy`, `planning.py` | Explicit engine variants, domain baselines, collector preference and model/RAG/partial policies. |
| `nerdush.planning-authority/v1` | `PlanningAuthority`, `planning.py` | Actor/scope/catalog-bound trusted grant, including canonical targets and validity; not mutation approval. |
| `nerdush.turn-plan/v2` | `CompiledTurnPlan`, `planning.py` | Authoritative plan plus assignments, optional gaps, waves, retrievals, denial/clarification state and validation/persistence policy. |
| `nerdush.lifecycle-policy/v1` | `LifecyclePolicy`, `lifecycle.py` | Investigation round bound and asynchronous port timeout. |
| `nerdush.turn-request/v1` | `TurnRequest`, `lifecycle.py` | Trusted normalized input, authority, explicit directives and optional canonical parent intent. |
| `nerdush.execution-round-request/v1` | `ExecutionRoundRequest`, `lifecycle.py` | Immutable plan, deadline, stable operation key, remaining model budget and optional authorized evidence continuation. |
| `nerdush.execution-round-result/v1` | `ExecutionRoundResult`, `lifecycle.py` | Request-bound result, reported model usage and proposed additional planned acquisitions. |
| `nerdush.composition-request/v1` | `CompositionRequest`, `lifecycle.py` | Exact execution/input, repair attempt, remaining model budget and prior validation feedback. |
| `nerdush.composition-result/v1` | `CompositionResult`, `lifecycle.py` | Request-bound answer draft and model-call accounting. |
| `nerdush.approval-request/v1` | `ApprovalRequest`, `lifecycle.py` | Challenge bound to request, actor, scope and immutable plan. |
| `nerdush.turn-resume/v1` | `TurnResume`, `lifecycle.py` | Exact challenge response with an authenticated approval grant; no arbitrary graph state update. |
| `nerdush.turn-state/v2` | `TurnState`, `lifecycle.py` | Typed checkpoint, phase results, loop counters, usage, trace and terminal status. |
| `nerdush.engine-policy/v1` | `EnginePolicy`, `engines.py` | Explicit investigation refresh proposal policy. |
| `nerdush.acquisition-request/v1` | `AcquisitionRequest`, `engines.py` | Exact planned tool-step and retrieval scope for the acquisition owner. |
| `nerdush.acquisition-result/v1` | `AcquisitionResult`, `engines.py` | Step outcomes, exact observations and separately typed knowledge/style. |
| `nerdush.artifact-write/v1` | `ArtifactWrite`, `engines.py` | Scoped idempotent full-payload retention request. |
| `nerdush.action-run-request/v1` | `ActionRunRequest`, `engines.py` | One root action in the initial approved execution round. |
| `nerdush.action-tool-request/v1` | `ActionToolRequest`, `engines.py` | Nested DSL path, exact tool invocation, targets and obligations. |
| `nerdush.action-tool-result/v1` | `ActionToolResult`, `engines.py` | Typed retained tool value, envelope and provenance-bound observations. |
| `nerdush.action-receipt/v1` | `ActionReceipt`, `engines.py` | Root action result and complete nested step records. |
| `nerdush.action-run-result/v1` | `ActionRunResult`, `engines.py` | Exact action request, step outcome, observations and retained receipt binding. |

Helper values in `identity.py` define scope, canonical targets, artifact
references, time windows and structured problems. In `policy.py`, model
permissions, knowledge acquisition, output shape and execution limits remain
separate policies. A model profile does not imply permission to call tools.

## 4. Boundary checks and owner call sites

Implementation: [`invariants.py`](../../src/nerdush/contracts/invariants.py).
These are synchronous, side-effect-free checks, not orchestration.

| Future boundary owner | Check | Rejects |
|---|---|---|
| `turn`: after understanding | `check_intent(input, intent, analysis)` | Wrong input/turn/scope, wrong UD reference or silently discarded supplied analysis. |
| `turn`: after planning | `check_plan(input, intent, catalog, policy_snapshot, plan)` | Changed snapshots, incompatible engine, unresolved execution, changed targets/output/action slots, removed/weakened obligations, unknown capability/tool/path/function/schema or undeclared mutations. |
| `turn` / engine result boundary | `check_execution(plan, result)` | Wrong plan/scope, changed intake memory or evidence obligations, omitted/failed mandatory step reported complete, unplanned RAG, missing required authoritative knowledge or disallowed partial result. |
| `prompting` / model request boundary | `check_prompt(input, memory, plan, prompt)` | Model forbidden, wrong snapshot/lineage, C content drift, rewritten D/E, extra or reordered model tools, output budget above policy. |
| `models`: response boundary | `check_model_output(prompt, plan, output)` | Wrong turn/provider/model, unauthorized tool proposals or per-response tool proposals over budget. |
| `tools`: invocation boundary | `check_tool_call(plan, invocation)` | Wrong binding, origin-specific unauthorized tool, mutation without approval reference. |
| `tools`: result boundary | `check_tool_result(invocation, result)` | Wrong invocation, turn or scope. |
| `tools` / approval gate | `check_approval(input, plan, grant, now)` | Wrong actor/scope/plan, rejected decision, future/expired approval or missing approval policy. |
| `turn`: before commit | `check_outcome(plan, result, outcome)` | Wrong exact draft/result/plan, language mismatch, repair budget excess or complete answer to incomplete execution. |
| `memory`: commit result boundary | `check_persisted(commit, receipt)` | Different commit, wrong canonical user/assistant pair, validation digest or attachments. |
| `transport`: delivery boundary | `check_delivery(input, receipt, state)` | Wrong committed turn, receipt fingerprint, scope, request key, channel or destination. |
| `memory`: active-segment updates | `check_memory_append(previous, current)` | Segment/scope switch, stable L2 mutation, rewritten or removed L1 prefix. |

The plan accepts seven engine identifiers: `conversation`, `action`,
`evidence_query`, `investigation`, `consultation`, `provenance`, `clarification`.
Unknown/failed understanding is not coerced to a conversation. A clarification
plan may pause obligations but cannot execute them or claim their completion.

Conversation, clarification and provenance plans have no infrastructure tool
authority or execution steps. A knowledge policy can still explicitly request
RAG; knowledge retrieval is not synonymous with giving the model tools.

Plan steps are a topologically ordered dependency list with registered binding
IDs. Stage 7 executes registered action bodies and reducer/renderer bindings.
Stage 8 implements pagination, fan-out scheduling and current permission checks
through an injected authority provider; real service/client configuration stays external.
The presence of a descriptor alone is not execution proof; retained receipts
and checked observations report what happened.

## 5. Evidence semantics and full-data collection

Coverage identity is `(target_id, data_path, time_window)`, with freshness and
accepted statuses on the requirement. An observation must match its requirement
ID and exact key; relabelling host A's data as host B is rejected. A source
failure, stale or truncated result cannot satisfy a mandatory requirement.
`absent_by_state` and `not_applicable` need provenance and must be explicitly
acceptable to the plan. Optional missing requirements are not mandatory gaps.

Completeness is evaluated at the bundle's explicit `as_of` time; the future
executor must supply a trustworthy clock/current completion timestamp. The
contract does not continuously re-evaluate a stored result against wall time.
An observation reported as present needs an observation time and retained raw
reference; live obligations require an explicit maximum age.

Single entities, fixed multiple entities and typed collection selectors are
representable. A collection-level aggregate is not evidence of per-member
coverage. The future planner/acquirer must resolve membership and produce
explicit per-target requirements/coverage where the requested output needs
every host. No hidden limit or sampled-subset success claim is introduced here.

Internal collectors are governed by permissions, deadlines, cancellation and
resource concurrency, not the model's tool-call or token budget. `ToolResult`
keeps raw and projection references distinct; a projection cannot be supplied
without a retained raw reference. Stage 8 supplies scoped SQLite retention,
full reads/chunk reads, collection receipts and a projection index. Stage 9 prompt
assembly omits duplicate wrappers when full typed outputs exist; it does not
rewrite or truncate these retained values.

`ArtifactRef` identifies data by a typed schema, content fingerprint and access
scope. The scope is the authorized audience of the reference. A future adapter
can create a scoped view of permitted shared/historical data; this stage does
not authorize arbitrary cross-tenant or cross-session reference reuse.

## 6. L1/L2/L3 and cache boundaries

Memory storage and provider prompt caching are different mechanisms.

| Block | Contract representation | Stability |
|---|---|---|
| A | `PromptAssembly.system_text` + lineage system version | Stable until policy/version changes. |
| B | Ordered `tools` + tool-surface version | Exact authorized schemas and order; no profile-derived tools. |
| C | `stable_catalog_text` + frozen memory catalog reference | Frozen during one active segment; its typed `JsonObject` fingerprint must match the artifact digest. |
| D | Tuple of `CanonicalTurn` user/validated-assistant pairs | Append-only; no raw tool messages, failed attempts or repair drafts. |
| E | `current_user_text` | Exact current input, not already present in D. |
| F | Typed dynamic suffix blocks | Current evidence, retrieved knowledge/history, dynamic memory and request-local context. |

After validation and commit, the current user message and accepted answer form
one new canonical D pair. The next request becomes E. F is not copied into D.
`check_memory_append` protects the unchanged prefix and stable L2 snapshot;
rollover is a separate operation, not an excuse to mutate an active segment.

The logical prefix fingerprint uses A/B/C/D plus provider/model and segment
lineage, and excludes E/F. This is a diagnostic identity, **not a provider cache
key or a cache-hit guarantee**. D naturally changes when a new pair is appended;
the earlier message prefix can remain reusable. Provider serialization, tool
placement, token counting, attachment representation and actual cached-token
measurement remain model-adapter work. E/F ordering may also limit how much of
a previous full request matches the next provider request.

Every candidate has its own context/input/output budgets. Failover changes
provider/model cache lineage and must rebuild/check the candidate prompt; it
cannot inherit a predecessor's cache-hit claim. Missing usage metrics are `None`,
not fabricated zeroes. No provider SDK type appears in these contracts.

## 7. Optional RAG and extensions

Live evidence, RAG knowledge, conversation memory and style are different
types. Knowledge items declare `documentation`, `historical_record` or
`unverified` authority and always `untrusted_data` trust. They cannot be passed
as live evidence observations. Trust labels are a data contract; they do not
prove that a future model will resist prompt injection.

Knowledge policy is `disabled`, `optional` or `required`, with explicit source
IDs. Required knowledge needs an authoritative item from every planned source.
Stage 11 implements local retrieval, ACL checks before ranking, explicit source
freshness and retained version provenance; see [knowledge.md](knowledge.md).
Live corpus relevance and provider quality remain later acceptance work.

Catalog descriptors declare capabilities, engines, tool/action/function IDs,
data paths, schemas, knowledge sources and mutations. Duplicate global binding
ownership fails. New domains can add declared schemas and bindings without a
new top-level lifecycle or route-specific exception fields. Executable registry
construction, schema resolution and domain resource discovery are not part of
this stage. New NLP resources must still use the shared UD pipeline.

## 8. Validation, commit and delivery

A `ValidatedOutcome` accepts only an `accepted` verdict whose plan, execution
and draft fingerprints match exactly. Editing the draft invalidates that
binding. This prevents accidental draft/verdict mix-ups; it is not a substitute
for semantic checking of factual claims, citations or table completeness.

`TurnCommit` carries the expected intake memory fingerprint. Stage 10 implements
its optimistic concurrency check and atomically combines canonical append,
idempotency record and outbox work in the memory SQLite transaction. The values
and `Protocol` alone do not supply those transaction guarantees.

Delivery remains separate. Each planned part is pending, sent, failed or
unknown; sent needs an attempt and remote acknowledgement. The aggregate state
must agree with all parts. A timeout with unknown remote outcome stays unknown.
Commit success is not delivery success, and a request key alone does not
provide exactly-once external delivery. Stage 8 implements durable operation
claims and binds an approval to one execution (including its nested invocations).
Unknown effects require reconciliation; this is not external exactly-once delivery.

## 9. Representability and regression coverage

Tests are under [`tests/contracts/`](../../tests/contracts/). They use synthetic
data only; no credentials, service instances, model calls or live targets.

| Behavior family | Contract-level coverage |
|---|---|
| Conversation, provenance, clarification | Tool-free plan shapes; no silent escalation. |
| Deterministic baseline DSL | `compare_hosts`, `fleet_resources`, `host_group_report`, `host_logs_today`, `host_status`, `monitoring_summary`; explicit action IDs/slots preserved. |
| Query / investigation | Single, multiple and collection targets; output text/table/report/structured shapes. |
| Consultation | E2/E3/E4 survive planning; downgrade rejected. |
| UD / adaptive / explicit interpretation | One intent schema; shared UD reference cannot disappear. |
| Follow-up | Explicit parent + retained canonical target IDs. |
| en/es/he/pt/ru | Language metadata and UD structure are representable; this does not execute Stanza or establish linguistic recall. |
| Evidence failures | Host-specific gaps, exact path/window, stale/absent/failed/truncated statuses, scope/freshness and no writable completeness flag. |
| Cache / memory | Frozen C, append-only D, E-to-D canonical commit, dynamic suffix separation, candidate lineage/budget. |
| Tool / model policies | Internal vs model authority, catalog declarations, mutation gates and tool proposals. |
| RAG | Optional vs required, source/scope isolation, no live-authority substitution. |
| Validation / persistence / delivery | Exact digest chain, repair budgets, canonical pair consistency, pending/partial/unknown/sent distinctions. |

These are representability and invariant fixtures, **not V1 feature parity or
end-to-end route tests**. Real five-language compiled-catalog acceptance is
tested separately by the Stage 4 NLP gate. Stage 0 runtime findings and full
V1 feature parity still need their domain/integration acceptance work.

## 10. Verification and schema evolution

```sh
python3 -m pip install -r requirements-v2.txt
python3 scripts/check_architecture.py
PYTHONPATH=src python3 -W error -m unittest discover -s tests -p 'test_*.py' -v
PYTHONPATH=src python3 scripts/contract_schemas.py --check
PYTHONPATH=src python3 scripts/contract_schemas.py --schema nerdush.turn-plan/v1
python3 -m compileall -q src scripts tests
```

The export command emits a complete Draft 2020-12 JSON Schema, including nested
definitions. `schemas/v2/contract-fingerprints.json` snapshots the canonical
schema fingerprints, not the full generated documents. Drift fails tests/CI.
Pydantic is pinned so schema generation does not silently change underneath
the gate. Constructor/cross-field invariants still require Python validation;
JSON Schema cannot express all semantic predicates in this module.

Review incompatible wire changes as schema revisions; add an explicit codec
version and conversion policy when needed. Do not update a hash merely to make
CI green. Semantic changes also need invariant tests because schema hashes
alone cannot detect changes to Python validation logic.

Historical stage stops remain in their reports. Stage 5 changes the implemented
`PlanCompilerPort` to consume the exact memory and trusted authority snapshot;
the compiler instance is bound to catalog and operator policy. V2 plan obligation
checks permit strengthening without weakening; the V1 exact-equality rule stays
unchanged. See [planning.md](planning.md) for these semantics and the new wire roots.
Stage 6 adds `TurnUnderstandingPort`, `RoundExecutionPort`, and `CompositionPort`
in `lifecycle_ports.py`. The first preserves the UD analysis alongside intent;
the second carries continuation and approval explicitly. The earlier single-shot
`ExecutionPort` remains a contract, but is not the round port used by the graph.
Stage 7 supplies `EngineRuntime` for that port, with new acquisition, action-tool
and artifact seams in `engine_ports.py`. `engine_checks.py` checks exact scope
and raw provenance; `target_bindings.py` shares declared identity resolution
between planning and Action DSL. See [engines.md](engines.md) for guarantees
and [lifecycle.md](lifecycle.md) for checkpoint/transition behavior.
Stage 8 supplies acquisition contracts in `acquisition.py`, the Context Broker,
tool runtime, durable evidence storage and operation claims. Stage 9 implements
common composition and outcome validation. Runtime startup, live/provider adapters
and deployment remain outside this checkpoint.
Stage 10 implements canonical memory transactions, frozen catalogs, exact archives
and cache measurements; see [memory.md](memory.md). Stage 11 adds the knowledge
contracts below. Stage 12 adds transport contracts; the current stop is before Stage 13.

## 13. Stage 10 memory and cache contracts

See [memory.md](memory.md) for exact behavior and limits. Ten additive roots are
registered: `MemoryPolicy`, `MemoryRecord`, `MemoryDynamics`, `MemoryCatalog`,
`ConversationArchive`, `ArchivePassport`, `SegmentBudget`, `MemoryJob`,
`CacheObservation`, `CacheReport`. The graph checkpoint root is explicitly
`nerdush.turn-state/v2`, carrying `validation_audit`; the previous ephemeral v1
checkpoint is not decoded implicitly. All other 60 pre-existing root schema
fingerprints are preserved. Stage 10 closed with 71 registered roots.

`MemoryPort.commit` receives `CommitContext` alongside the unchanged `TurnCommit`.
The actual memory adapter verifies the retained accepted verdict, atomically
appends canonical history, stores context/receipt and creates a delivery job.
`MemoryDynamics` retains the canonical parent and next global sequence through
rollover even with zero D overlap. The single prompt assembler consumes these
snapshots. Cache measurements distinguish logical-prefix continuity from actual
provider-reported cached input. Missing reported measurements stay unknown.

## 14. Stage 11 knowledge contracts

Seven additive roots in `contracts/knowledge.py` bring the total to 78. All 71
pre-existing root schema fingerprints remain unchanged.

| Root | Purpose |
|---|---|
| `KnowledgeRuntimePolicy` | Explicit SQLite, chunking, embedding batch and ranking configuration. |
| `KnowledgeDocument` | Full versioned source text, provenance, authority, validity and document ACL. |
| `KnowledgeQuery` | Explicit objective binding through the existing PlanCompiler. |
| `IndexedDocument` | Complete exact-offset chunks, term counts and optional version-bound vectors. |
| `KnowledgeSearchRequest` | Trusted actor grants, source authority, query, deadline and freshness. |
| `KnowledgePassage` | Exact retained source fragment, document/index/query fingerprints and ranking metadata. |
| `KnowledgeSearchResult` | Bound result, selected passages and explicit freshness/source gaps. |

The existing retrieval, ContextBundle and memory schemas are unchanged. Source
handlers receive the new trusted request ABI and return the declared result.
Common execution validation now checks authoritative required knowledge for
every selected source. See [knowledge.md](knowledge.md).

## 15. Stage 12 transport contracts

Three additive roots bring the total to 81; all 78 prior root fingerprints are
unchanged. `TelegramPolicy` binds explicit channel identity, access and operational
timeouts. `TelegramMessage` retains exact text and separated untrusted context.
`TransportAdmission` binds the normalized actor/conversation to a typed request,
graph state and canonical receipt, while distinguishing pending, running, paused,
done and unknown work. SDK objects and Telegram secrets never cross these roots.

The existing `TurnInput`, `TurnRequest`, `TurnState`, `TurnResume`, approval,
canonical memory and delivery schemas are unchanged. Stage 12 adds fenced memory
methods for each send boundary, without altering canonical commit semantics.
See [transport.md](transport.md) for the exact transport/recovery guarantees and
remaining live integration gates.
