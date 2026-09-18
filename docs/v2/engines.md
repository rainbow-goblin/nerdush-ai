# Nerdush AI V2 — Stage 7 execution engines and Action DSL

Status: implemented on `v2-rebuild`; this is a component checkpoint, not a running bot.
The common graph is unchanged. There is no V1 import or runtime fallback.

## 1. Delivered scope and ownership

`EngineRuntime` implements the existing `RoundExecutionPort`. It consumes one
immutable `CompiledTurnPlan` and its exact memory snapshot. It does not interpret
user text again, infer a new engine, choose a model or create a new top-level graph.

The runtime executes seven strategies, validates acquisition results, preserves
raw references, runs deterministic Action DSL recipes and proposes bounded,
already-planned evidence refreshes for investigations. It returns one
`ExecutionRoundResult` to the graph.

Acquisition scheduling and durable raw storage now have Stage 8 implementations
behind these injected ports; see [acquisition.md](acquisition.md). Live domain
service clients still require explicit registration. Final answer composition and semantic validation
remain the common Stage 9 phase. Consequently, a completed execution here is
not a delivered user answer, and E2/E3/E4 preservation is not a claim that real
consultation models have run. Memory and transport remain later stages.

## 2. Explicit construction

`app/engines.py::prepare_engines` receives the immutable runtime catalog,
`AcquisitionPort`, `ActionToolPort`, `ArtifactSinkPort`, `EnginePolicy` and an
optional clock. It constructs `ActionRuntime` and `EngineRuntime`; import alone
does nothing. Supply the returned runtime as the execution port in
`turn.graph.LifecyclePorts`.

`config/v2/engines.json` enables two investigation proposals: refreshing explicit
transient failures and refreshing expired evidence. The graph's existing
`config/v2/lifecycle.json` limits the total execution rounds to three. These are
different controls: an engine proposes permitted work; the lifecycle admits or
rejects another round.

There is deliberately no `ModelPort` in this execution runtime. All its reported
model usage is zero. The exact consultation level, profile class, remaining
model allowance and common evidence result reach `compose_answer` unchanged.
This avoids a second synthesis path inside an engine. It does not implement
provider selection or a reviewer committee ahead of Stage 9.

## 3. Common execution order

1. Revalidate the typed round request, catalog fingerprint and exact memory
   fingerprint/scope. Check the deadline, authority expiry and remaining model
   allowance against the plan.
2. For approval-required work, check the grant's actor, scope, plan digest,
   approved decision and validity interval. An unexpected grant is rejected.
   Adapter-level atomic claiming is separate from this check; Stage 8 supplies
   the SQLite operation/approval journal.
3. Accept only compiler-emitted tool/action operations. Actions belong to the
   action engine. Continuations belong only to non-mutating investigations and
   only to existing collector-owned, idempotent read steps whose dependencies
   have completed.
4. Dispatch by `plan.engine`; no classification or route-name heuristics occur.
5. Process the compiler's execution waves. A failed dependency produces an
   explicit blocked step and failed observations for its assigned obligations.
6. Send the complete runnable tool batch and the wave's explicit retrievals to
   the acquisition owner. Root actions run in their compiled dependency order.
7. Merge results by immutable step/requirement identity. Retain full raw
   references. Keep live evidence, knowledge, memory and style in separate
   context fields. Optional unmapped requirements remain explicit gaps.
8. Evaluate evidence completeness at the current completion time. All mandatory
   steps must complete; every required knowledge source must have authoritative
   content. Otherwise return partial only when the plan explicitly allows it,
   or failed. A complete render cannot override missing evidence.
9. Run the shared execution invariant check. Return a request-bound result and,
   only for investigation, any permitted additional step IDs. The graph retains
   ownership of composition, validation, repair, persistence and HITL.

The runtime checks time/authority at each I/O boundary. A cancellation propagates;
it is not converted to a successful or retryable response.

## 4. Strategy behavior

| Engine | Current execution | Result / restriction |
|---|---|---|
| `clarification` | No acquisition, action or model call. | Ordinary unresolved meaning becomes clarification. Denied authority becomes failure, not a request the user can bypass by clarifying. |
| `provenance` | Uses the frozen memory/archive references and any explicitly planned knowledge retrieval. | No new live infrastructure collection. Missing historical material is explicit failure. Final provenance presentation is composition work. |
| `conversation` | No infrastructure steps. May perform explicitly planned knowledge retrieval. | Passes isolated context to the common composer; does not grant model tools. |
| `action` | Executes compiled collectors and registered Action DSL recipes. | Model policy must be forbidden. Typed final output and all intermediate raw references are retained in an action receipt. |
| `evidence_query` | Acquires the exact plan requirements for one host, fixed host sets or a typed collection. | Missing evidence does not promote the request to investigation. |
| `investigation` | Acquires the same plan, then may request refresh of failed/stale mandatory collector requirements. | Only declared retryable failures or expired evidence qualify; no new tools, targets, retrievals or mutations. Lifecycle round limit remains authoritative. |
| `consultation` | Acquires the complete baseline and explicit knowledge policy, preserving E2/E3/E4 and output policy. | No silent downgrade or alternative evidence truth source. Model synthesis remains the common composition phase. |

Collection targets stay typed selectors. They are not silently converted into
one guessed host. A collection aggregate also does not prove individual member
coverage. Stage 8 implements complete pagination and exact requested coverage.
Member-level claims require explicit member identities/requirements from the
planning/domain integration; the broker does not invent them from an aggregate.

## 5. Deterministic Action DSL

The generic runtime executes catalog-registered `ActionSpec` and
`ActionStepSpec` records. No arbitrary Python import, `eval`, text template
interpretation or embedded LLM step is accepted.

| Step kind | Owner and behavior |
|---|---|
| `tool` | Invokes the exact permitted tool through `ActionToolPort`. |
| `collector` | Resolves the registered collector to its hidden read-only tool. |
| `function` | Calls a registered deterministic function with its validated input value. |
| `reducer` | Same typed function boundary; receives the complete bound payload. |
| `renderer` | Same boundary; its typed output is retained, not sent directly to transport. |
| `action` | Recursively executes a registered recipe, preserving nested DSL path and target roles. |

Before executing a recipe, the runtime checks its complete nested binding closure
against plan capability ownership, permitted tools, declared tool effects and
internal-tool authority. Catalog validation already rejects cycles and invalid
recipe references; the runtime also rejects recursive action cycles.

Arguments come only from explicit slot, prior-step or literal bindings. Object
and array paths are strict; a missing path fails. Every input and output must
validate against the registered concrete schema. Python dicts returned as
untyped function outputs are rejected. Both synchronous and asynchronous
registered functions are supported; synchronous functions execute in a worker
thread. They must be pure: cancellation cannot forcibly stop Python thread
code, so effectful operations belong behind the tool port.

Identity-bearing arguments are constrained to the root plan step's canonical
target set. Understanding, planning and execution share `contracts/target_bindings.py`:
explicit `x-nerdush-bind` identity sources (`target_id`, `canonical_name`,
`selector`) are authoritative; otherwise identity slots use canonical names.
After its one UD match, understanding serializes the verified target in the
declared argument form. Adaptive action validation applies the same exact binding;
it cannot substitute a display alias for a field declared as `target_id`.
NLP identity slots retain their existing string-schema requirement: canonical
names and target IDs are supported there; object selectors are explicit typed
planning/DSL bindings, not a new NLP parser mode.
`x-nerdush-slot` still restricts entity/collection kind and entity type. Text slots
are not interpreted as target names. Unknown or ambiguous identities fail.

This fixes a Stage 5 inconsistency exposed by actual fleet/group execution:
planning previously compared every identity slot with `canonical_name`, even
when its schema explicitly required `target_id`. The existing planning fixtures
are updated to submit the declared identity form. This is not fuzzy alias
matching and does not broaden the target grant.

Dependencies must complete before downstream steps can run. A partial or failed
collector cannot feed a reducer/renderer as if it completed. A failed root action
blocks its dependent later root actions. An unknown tool outcome is never
automatically retried; in a mutation-bearing recipe it blocks all remaining
work, including independent nested recipe branches, pending reconciliation.

Every retained value has a typed artifact reference and content digest. A final
`ActionReceipt` records nested paths, registered binding IDs, input digests,
statuses, problems, output references and raw references. It is retained before
the action returns. The receipt's reference is included in `StepOutcome.raw_refs`.
The common composer can consume this receipt through its storage owner later;
the engine does not invent or persist a canonical answer itself.

## 6. Data volume, evidence and knowledge

No target-count, row-count, raw-byte or model-token truncation is applied in
engines or Action DSL. A regression submits all 328 targets in one acquisition
batch even with zero model tool-call budget. Another passes a payload larger
than 60 KB intact through the real reducer and renderer invocation path while
the deterministic plan has zero model output tokens.

These tests verify the boundary, not live fan-out throughput. Resource concurrency,
deduplication, pagination, cancellation and deadlines belong to acquisition.
Model-specific packing happens only at the later model boundary.

For every returned observation the runtime checks the exact requirement ID,
target, data path and time window. Raw provenance must belong to the particular
owning step, not merely another successful step in the batch. Future observation
times and wrong-scope references fail. Stale or missing data does not satisfy a
mandatory live requirement.

Knowledge retrieval must use the exact planned source list. Documentation,
historical records, unverified knowledge and style retain their declared
authority. Knowledge cannot satisfy live evidence. Required knowledge needs
an authoritative item from **each** required source. Style-only sources populate
only the style field. Retrieval and ranking implementations remain Stage 11
work; Stage 7 establishes an executable, checked seam rather than performing
external RAG calls.

## 7. Failure, continuation and replay semantics

| Event | Current behavior |
|---|---|
| Acquisition adapter raises an unknown exception | Sanitized `acquisition_outcome_unknown`, explicit failed steps/evidence; not automatically retryable. |
| Adapter returns wrong request, scope, obligation or provenance | Contract violation; common graph fails the phase. |
| Action tool raises or times out | `action_tool_outcome_unknown`; no blind retry. Partial external effects remain the adapter's reconciliation responsibility. |
| Registered deterministic function raises | Sanitized `action_function_failed`; dependent recipe work is blocked. |
| Storage gives a wrong scope/schema/digest | Reject; never declare a retained successful result. |
| Typed source result reports a retryable failure | Investigation may propose its existing idempotent read step; other engines do not. |
| Mandatory evidence is expired | Investigation may propose refresh, controlled by engine policy. |
| Investigation asks beyond lifecycle round bound | Existing graph returns explicit budget exhaustion; no fabricated complete answer. |
| Cancellation or lost execution acknowledgement | Existing checkpoint/reconciliation rules prevent automatic effect replay. |
| Same completed request is submitted again | Existing graph returns its completed checkpoint without repeating tools. |
| Answer repair is requested | Composition/validation policy applies; collection/actions are not replayed. |

A continuation preserves unrelated step results, evidence, memory, knowledge and
style. It refreshes only the explicitly admitted step IDs. Stable tool operation
keys include round operation key, root action, nested DSL path, tool and arguments.
They are inputs to adapter idempotency; they do not themselves create a distributed
lock or atomic side effect.

## 8. Code map

| File / symbol | Responsibility |
|---|---|
| `src/nerdush/engines/runtime.py::EngineRuntime` | Common execution, waves, acquisition validation, status and refresh proposals. |
| `src/nerdush/engines/strategies.py` | Seven fixed strategy handlers; no semantic re-routing. |
| `src/nerdush/actions/runtime.py::ActionRuntime` | Nested deterministic DSL, tool/function execution and retained receipts. |
| `src/nerdush/actions/bindings.py` | Explicit slot/step/literal paths and runtime target restriction. |
| `src/nerdush/contracts/target_bindings.py` | Shared schema-declared target identity interpretation. |
| `src/nerdush/contracts/engines.py` | Nine new versioned roots and nested execution record values. |
| `src/nerdush/contracts/engine_checks.py` | Round authority, exact acquisition scope, provenance and knowledge checks. |
| `src/nerdush/contracts/engine_ports.py` | Acquisition, tool, artifact and action runtime seams. |
| `src/nerdush/app/engines.py` | Explicit configuration and construction. |
| `config/v2/engines.json` | Investigation refresh proposal policy. |
| `tests/engines/fixtures.py` | Controlled in-memory acquisition/tool/storage doubles; real compiler/catalog/runtime. |
| `tests/engines/test_execution.py` | Seven families, completeness, volume, knowledge and negative boundaries. |
| `tests/engines/test_actions.py` | Actual DSL execution, full payloads, nested roles and failures. |
| `tests/engines/test_lifecycle.py` | Real engines in the common LangGraph, HITL, bounded refresh and replay. |
| `tests/engines/test_understanding.py` | Real understanding service, planner, DSL and graph together; one UD parse and consistent explicit identity forms. |

## 9. Acceptance limits and next stage

All six existing monitoring action families are exercised with schema-valid,
controlled capability registrations. They demonstrate generic engine/DSL behavior,
not migrated monitoring adapters or V1 feature parity. In particular, the synthetic
comparison recipe demonstrates left/right role and evidence preservation; its
renderer is not the final user-facing comparison report.

Stage 7 does not add live infrastructure clients, a durable artifact store,
provider SDKs, final answer synthesis, semantic answer validation, conversation
memory rollover, vector storage, Telegram delivery or an application entry point.
No container restart, Docker build, main-branch update, credentials, Redis or
development data change is part of this checkpoint.

Stage 8 now implements complete raw retention and collection scheduling behind
these ports, with scoped authority, resource lanes, deduplication, per-target
coverage and explicit failures. See [acquisition.md](acquisition.md) and the
[Stage 8 report](stage-8-report.md). The preceding Stage 7 report remains a
historical acceptance record. Model-facing packing remains a separate boundary.
The current stop is before Stage 9, composition and answer validation.
