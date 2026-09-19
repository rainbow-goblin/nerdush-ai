# Nerdush AI V2 — executable turn lifecycle

Status: common graph implemented in Stage 6; execution, acquisition, answer and Stage 10 memory ports connected on
`v2-rebuild`. This document describes implemented transitions, not a running bot.
No V1 runtime code is imported.

## 1. Ownership and entry points

`src/nerdush/turn/graph.py::TurnLifecycle` builds the actual LangGraph
`StateGraph`. `app/lifecycle.py::prepare_turn_lifecycle` is the explicit composition
entry point. Construction requires a catalog summary, planning policy, lifecycle
policy, phase ports and an explicit checkpointer. Nothing is constructed by importing
the root package. `config/v2/lifecycle.json` sets three investigation rounds total
and a 30-second asynchronous intake/understanding/persistence port timeout.

The public facade exposes `run(TurnRequest)`, `inspect(RunIdentity)`,
`resume(RunIdentity, TurnResume)` and a read-only `topology()` description.
There is no public graph `update`, `goto`, arbitrary `Command` input, or direct
node execution API. `RunIdentity` must come from authenticated transport; hashes
are binding values, not authentication or signatures.

The seven node names are fixed:

| Position | Node | Phase owner / input → output |
|---|---|---|
| 1 | `intake` | Memory load port; authenticated `TurnRequest` → checked `MemorySnapshot`. |
| 2 | `understand_turn` | Stage 4 `UnderstandingService` / `TurnUnderstandingPort`; input + memory + explicit directives + optional parent → `UnderstandingResult` (UD analysis + intent). |
| 3 | `compile_plan` | Stage 5 `PlanCompiler` / `PlanCompilerPort`; intent + frozen inputs + authority → `CompiledTurnPlan`. |
| 4 | `execute_plan` | Stage 7 `EngineRuntime` / `RoundExecutionPort`; `ExecutionRoundRequest` → `ExecutionRoundResult`. |
| 5 | `compose_answer` | Stage 9 `AnswerComposer` / `CompositionPort`; `CompositionRequest` → `CompositionResult`. |
| 6 | `validate_outcome` | Stage 9 async `OutcomeValidator` / `ValidationPort`; `OutcomeValidationRequest` → `OutcomeValidationResponse` (verdict, usage and audit reference), optionally sealed `ValidatedOutcome`. |
| 7 | `persist_turn` | Stage 10 `MemoryService` / `MemoryPort.commit`; `TurnCommit` + `CommitContext` → checked `PersistedTurn`. |

Stage 6 implements scheduling, cross-phase guards, checkpointing and trace.
Stage 7 supplies execution engines and Action DSL without changing graph edges.
Stage 8 supplies acquisition/storage, Stage 9 supplies composition and validation,
and Stage 10 supplies canonical memory and outbox storage.
The graph receives all owners through injected ports. Live provider/domain clients remain integration work. Stage 6 tests retain their clearly named phase doubles;
`tests/engines/test_lifecycle.py` connects the real engines and Action DSL.
Actual Stage 4 understanding and Stage 5 planning are also exercised with the graph.

## 2. Exact graph transitions

| From | Condition | Next |
|---|---|---|
| START | New accepted request key | `intake` |
| `intake` | Memory scope and digest match, current grant, turn absent from history | `understand_turn` |
| `understand_turn` | Valid intent/UD/input/parent/directive bindings | `compile_plan` |
| `compile_plan` | Valid plan, including explicit denial/clarification | `execute_plan` |
| `execute_plan` | Approval required and no grant | LangGraph interrupt inside this node; no executor call. |
| Interrupted `execute_plan` | Exact, current approved grant and fresh pending checkpoint | Resume the same node, then execute the same plan. |
| Interrupted `execute_plan` | Exact, current rejected grant | END with `cancelled`; no executor/composer/commit. |
| `execute_plan` | Authorized additional evidence proposal, rounds remain | `execute_plan` with the same plan and previous result. |
| `execute_plan` | No continuation proposal | `compose_answer` |
| `compose_answer` | Request/draft/provenance/budget guards pass | `validate_outcome` |
| `validate_outcome` | Accepted and common outcome invariants pass | `persist_turn` |
| `validate_outcome` | Repair required and plan repair budget remains | `compose_answer` with exact draft and feedback. |
| `validate_outcome` | Rejected or repair budget exhausted | END with `rejected`; no commit. |
| `persist_turn` | Exact canonical receipt and expected sequence | END with `completed`. |
| Any phase | Port failure, timeout or violated boundary contract | END with `failed`; downstream phases are not run. |

No engine-specific or domain-specific node is created. All seven engine families
and E2/E3/E4 use the same topology. Conditional edges are based on typed lifecycle
outcomes. Nodes never call each other's functions. The graph has only two back
edges: execution-to-execution and validation-to-composition. HITL resumes a
suspended node; it does not restart intake/understanding/planning.

## 3. Intake, understanding and planning

`TurnRequest` already contains normalized `TurnInput` and a trusted
`PlanningAuthority`. Channel parsing/authentication belongs to Stage 12 transport,
not the graph. Authority must match actor, scope and catalog. Its validity is
checked using the injected UTC clock before loading memory.

The loaded memory must match the input's exact snapshot digest and scope.
An already recorded turn ID is rejected. No user/assistant history entry is
written here. The current message remains current input until final commit.

Understanding is called once. Its canonical UD analysis is retained alongside
the resulting intent; the graph does not reparse, re-extract entities or call
an independent evidence detector. `check_intent` binds both values to the input.
Follow-up parent turn/digest must match the supplied canonical parent and current
memory. Explicit output/consultation directives cannot be silently changed.
`understand_request` remains the tool-free adaptive fallback inside this owner.

The compiler is called once. The graph checks the result against the frozen
input, intent, catalog, planning policy, full target grants, actor and authority
expiry. Model/knowledge/partial/deadline policies must match the configured engine
variant. Denied/unresolved plans remain explicit clarification plans with no
tools, acquisition steps or model authority. They are composed/validated through
the common lifecycle, without infrastructure execution.

The compiler is responsible for catalog dependency closure and resource-specific
permission checks. The graph does not duplicate this planner or select tools.
Future tool adapters must recheck current permissions at the time of actual use.

## 4. Execution envelope and the investigation loop

Every execution request carries the exact immutable plan, frozen memory,
zero-based round index, stable operation key, deadline, remaining model call/tool
budgets and optional approval. Round zero has no previous result. A continuation
has the previous plan-bound result and explicit additional step IDs.

An executor may propose more evidence; it cannot change intent, recompile a plan,
add scope, invent steps, or select a different engine. The graph permits a back
edge only for an investigation with no mutating tools, and only for already
planned collector-owned `tool` steps whose dependencies are completed. It never
repeats actions, reducers, renderers or consultation steps through this loop.

The next engine invocation must collect only the requested steps and merge its
results. Unrelated observations, step outcomes, knowledge and style must remain
unchanged. Exact target/path/window requirements, input memory and plan digest
are checked each round. A completed result cannot omit required steps or evidence.
Completion time must fall within the invocation; freshness is rechecked at the
observed completion time so an old `as_of` cannot conceal expired evidence.

Three rounds means one initial execution plus at most two additional rounds.
If an executor asks for another round at the bound, the turn fails explicitly;
it is not silently presented as successful partial evidence. Broader evidence
outside the compiled plan needs a newly authorized plan/turn in later engine
design, not a hidden authority expansion in this graph.

These are high-level lifecycle rounds, not collector-call caps. Internal fan-out,
pagination, aggregation and full raw data retention remain the executor/context
owners' responsibility. No 328-target scope truncation or model-token limit is
applied to raw internal collection.

## 5. Composition, validation and repair

Composition receives the original input, exact plan and execution result,
attempt number, stable operation key and remaining model allowance. Repair also
receives the previous draft and exact `repair_required` feedback. It cannot
request acquisition or choose a new route through this interface.

The graph verifies turn/scope/plan/result/language bindings and rejects invented
evidence references. References must come from the returned live observations,
step raw references, retrieved knowledge, canonical historical attachments or
retrieved archive references. Historical citations do not satisfy live coverage.
Stage 9 creates retained answer receipts and performs common output/semantic
checks. User-facing attachment delivery remains a transport responsibility.

Reported model calls/tool calls are accumulated across execution rounds and
composition and semantic-review attempts. An owner gets the remaining allowance and must enforce it
before making requests; the graph rejects over-budget reports. A deterministic
plan has zero allowance. When mandatory evidence is incomplete and the plan
requires complete coverage, composition gets zero model allowance; a truthful,
deterministic failure draft can still pass through validation.

One common async validator receives the input, plan, execution, draft, attempt,
remaining model allowance and operation key. Its response binds the exact request,
includes model usage and a scoped audit reference. The graph accounts review calls
before either acceptance or repair. There is
no route-label-specific validator selection. Its verdict must bind the exact
draft/result/plan and expected attempt. Accepted output is sealed and checked
again by `check_outcome`; a validator cannot turn failed execution into a complete
answer by setting `status="accepted"` alone.

Repair returns only to composition. It never repeats NLP, planning, execution,
approval or acquisition. The initial attempt is zero; `max_repair_attempts` is
the number of additional compositions. Exhaustion or rejection prevents commit.
Stage 9 supplies structural checks, deterministic table rendering and a separate
model review invocation; see [composition.md](composition.md). Model review is
fallible and does not prove factual correctness. It never authorizes collection.

## 6. Approval, checkpoint and replay rules

The planner marks mutating authority with `approval_required`. Compilation
creates an `ApprovalRequest` tied to request, actor, scope, exact plan and
authority expiry. `execute_plan` calls LangGraph `interrupt` before any effectful
port invocation. The checkpoint records the pending task/interrupt.

The public `resume` facade checks authenticated `RunIdentity`, the exact
request/challenge, grant scope/actor/plan, decision timestamps and current grant
validity. The node checks the reply again after LangGraph resumes it. Only the
verified serialized `TurnResume` becomes `Command(resume=...)`. Caller-provided
state updates, `goto`, alternate plans or tools are never accepted.

LangGraph restarts an interrupted node from its beginning. Therefore the prefix
before `interrupt` has no effectful port calls. A resumed or expired grant cannot
renew expired planning authority. Rejected approval terminates without execution.

A cancellation after approval can leave the pre-interrupt state in the checkpoint.
The facade therefore also checks the actual pending task/interrupt and checkpoint
pending writes. Existing resume/error writes mean effects may have begun: another
resume is refused and reconciliation is required. This is tested after rebuilding
the graph with the same checkpointer, not only in one Python object.

Checkpoint identity hashes full tenant/thread/session scope plus request key;
actor is checked separately. A different actor cannot inspect the same request.
Same-key/different-payload delivery is rejected. Same-key identical delivery
returns an already completed/failed/rejected/cancelled result or genuine pending
approval without repeating phase calls. An unfinished non-interrupt run requires
reconciliation; it is not automatically replayed.

The facade serializes same-key calls within one graph instance using an async
lock. **This is not a multi-worker lease or exactly-once side-effect guarantee.**
A durable checkpointer and exclusive run admission remain integration requirements.
Stage 10 supplies transactional canonical memory; Stage 8 supplies durable tool
operation keys and approval claims. These do not alone provide multi-process
run admission or exactly-once recovery. The executor receives stable operation keys;
it must not treat graph approval as the tool layer's single-use claim.

## 7. Canonical memory and delivery

Only `persist_turn` calls `MemoryPort.commit`. It receives the unchanged user
input and accepted outcome plus the expected intake memory digest. Stage 10 also
passes `CommitContext` with canonical intent and retained validation audit. `TurnState`
is explicitly v2 so the audit survives checkpoint serialization. The receipt
must identify that exact commit, original user text, final assistant text,
validated outcome digest, attachments and next canonical sequence.

This is the lifecycle point at which the current input and final answer may be
appended to canonical L1 history (E becomes a canonical turn used by D next time).
Unaccepted repair attempts and failed phase payloads are not history. A truthful
validated failure/clarification answer is distinct from an unvalidated attempt
and may be committed.

The graph retains the supplied L2 segment/catalog identity and does not rewrite
history, summarize archives, roll segments or pack prompts. Stage 10 memory
owns durable snapshots/archives and pre-intake rollover; Stage 9 supplies the
single prompt assembler; Stage 10 records structural and provider cache metrics. RAG/live evidence/style remain separate typed context channels;
this graph adds no retriever and no alternate context router.

No delivery call is made. Canonical persistence and transport acknowledgement
remain separate states. A receipt can contain outbox IDs, but does not claim a
message was sent. If commit times out, fails or returns a corrupt receipt, the
turn reports `persistence_requires_reconciliation`; it never automatically
re-executes collection/mutations or retries an unknown commit.

## 8. Failure and trace

Each completed transition appends an immutable `PhaseEvent`: contiguous sequence,
phase name, transition outcome, input/output fingerprints and optional fixed
problem code. Trace is checkpointed with typed results and is independent of
prompt/history. It contains no raw tool data or exception payloads. A pending HITL
is represented by the compile event's `approval_required` outcome plus the actual
checkpoint interrupt; execution has not completed at that point.

Ordinary port/contract exceptions produce a failed phase and stop downstream
work. Unexpected exception messages are not copied into user-facing state.
Graph interrupts propagate as LangGraph control flow. Async cancellation also
propagates; an incomplete run then needs reconciliation. The facade translates
LangGraph's node-cancellation wrapper into Python cancellation.

Execution/compose/validation share the plan's absolute deadline, started at first
execution after approval and retained across loops. Human waiting does not spend
this execution deadline; authority/grant expiry still applies. Intake-memory,
understanding and commit have the explicit port timeout. Cancellation bounds the
await, not a guarantee that a remote mutation or already running Python worker
thread stopped. Adapters must honor deadlines and idempotency themselves.

## 9. Source locations and verification

| Location | Delivered responsibility |
|---|---|
| `src/nerdush/contracts/lifecycle.py` | Nine versioned roots, nested identity/budget/trace types. |
| `src/nerdush/contracts/lifecycle_ports.py` | Provider-neutral understanding, round execution and composition ports. |
| `src/nerdush/turn/graph.py` | Actual graph, typed checkpoint encoding, public facade, exact transitions, approval/replay checks. |
| `src/nerdush/turn/checks.py` | Snapshot/authority/parent/policy guards, round scope preservation, accounting and provenance checks. |
| `src/nerdush/contracts/invariants.py` | Reused cross-phase plan/execution/outcome/approval/receipt checks. |
| `src/nerdush/app/lifecycle.py` | Explicit config load and dependency injection. |
| `config/v2/lifecycle.json` | Reviewed lifecycle policy. |
| `requirements-v2-graph.txt` | Pinned LangGraph dependency closure. |
| `tests/turn/fixtures.py` | Synthetic phase doubles for isolated lifecycle checks. |
| `tests/turn/test_lifecycle.py`, `test_boundaries.py` | Real graph tests, cross-phase integration and negative cases. |
| `tests/engines/test_lifecycle.py` | Real Stage 7 execution strategies and Action DSL in this graph; controlled source/storage ports. |

The development checkpointer is explicitly in memory, with pickle fallback
disabled and no custom Python-object deserialization allowed. The graph's one
internal channel contains canonical JSON, revalidated on each phase boundary.
Checkpoint storage is not conversation memory. No durable adapter is chosen here.

Run the hermetic suite after installing `requirements-v2-graph.txt`; the existing
separate real-Stanza workflow is retained. The approved Stanza 4/1 thread policy,
UD catalog, NLP datasets and latency thresholds are unchanged.

Framework semantics checked against the official
[LangGraph interrupt documentation](https://docs.langchain.com/oss/python/langgraph/interrupts)
and the installed, pinned
[LangGraph 1.2.11 package](https://pypi.org/project/langgraph/1.2.11/).
Interrupt replay and checkpoint behavior are covered by executable tests against
that exact version; arbitrary future framework versions are not assumed compatible.

## 10. Current boundary

The lifecycle, engines, generic acquisition/storage, common composition/validation,
durable canonical memory, Stage 11 RAG and Stage 12 Telegram transport are implemented.
Provider/domain clients and application startup remain later stages. Transport owns
durable admission, session controls and independent delivery; see [transport.md](transport.md).
No V1 files, runtime entry points, main branch, Docker image, credentials, Redis
or running development data are changed. Stop after the Stage 12 report and await
explicit permission before Stage 13.

Stage 10 details: [memory.md](memory.md). Typed memory snapshots supply the canonical
previous intent; conflicting caller parents and closed sessions fail at intake.
Parent/sequence continuity survives zero-overlap rollover.
