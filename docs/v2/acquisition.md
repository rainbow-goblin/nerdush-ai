# Nerdush AI V2 — acquisition, Context Broker and evidence

Status: Stage 8 implementation on `v2-rebuild`. This is a component checkpoint,
not a running V2 bot. The existing graph, engine authority and UD understanding
remain unchanged.

## 1. Responsibility and call order

The PlanCompiler determines tools, target identities, data paths, time windows,
permissions and required evidence. The common lifecycle chooses execution rounds.
The engines execute dependency-ready steps; they do not choose another route.

For a tool-step batch the exact call order is:

1. `EngineRuntime` submits an `AcquisitionRequest` containing an immutable
   execution request and the selected plan step/retrieval IDs.
2. `ContextBroker.acquire` validates the round, rejects dependencies inside
   the same batch, and verifies that each collector owns the assigned tool/path.
   Infrastructure mutations are rejected here; they require the Action DSL.
3. Identical idempotent reads with equal tool, typed arguments and target IDs
   are grouped. Their evidence requirements are unioned. Non-idempotent reads
   are not grouped. Results are mapped back to every original step and requirement.
4. Bounded workers process every group and explicit retrieval. This is queueing,
   not a cap on the number of targets or calls.
5. `ToolRuntime.invoke` checks current authority, joins identical in-flight
   work, obtains resource slots and rechecks authority after queueing.
6. The durable journal atomically claims the exact invocation. A completed
   invocation returns its retained result after reference-integrity checks.
   A started invocation without a result requires reconciliation and is not
   silently replayed.
7. The typed async source adapter is called page by page. Each returned page is
   checked against the request, declared schemas, targets, paths and time windows,
   then retained in full.
8. A multi-page successful result is combined by its explicitly registered
   deterministic page reducer. Missing/failed reduction is an explicit failure;
   original pages remain available.
9. `EvidenceService` retains a collection receipt, full combined output, typed
   projections and an index. It produces exact evidence observations.
10. The journal records a known completed result. The broker restores per-step
    outcomes and validates its complete response. The engine applies its existing
    evidence/partial-result rules; final composition remains Stage 9.

Action DSL tools enter the same runtime through `invoke_action_tool`.
The action engine still owns recipe order, dependencies, reducers, renderers,
approval flow and whether a failed/unknown mutation blocks remaining actions.

No acquisition component examines user wording, chooses a model, reroutes a
request, invokes an LLM or truncates collection to a model token/tool budget.

## 2. Source adapter ABI

A registered tool implementation is an async callable:

```python
async def collect(request: SourcePageRequest) -> SourcePage:
    ...
```

The catalog's tool input/output schemas describe the domain arguments and raw
value, not this outer page envelope. Other registered functions retain their
existing validated domain-value ABI.

`SourcePageRequest` carries:

- The plan-bound internal invocation, including exact typed arguments, scope,
  tool ID and stable invocation ID.
- Canonical target references and the assigned evidence requirements.
- The absolute execution/authority deadline.
- An opaque cursor, initially absent.

`SourcePage` must echo the request fingerprint, return an explicit
`ok / partial / error` status, complete typed raw value when available,
explicit typed facts, and any next cursor/problem.

Each `SourceFact` identifies the exact target/path/window. A positive,
absence, not-applicable, stale or truncated claim requires a typed value and
observation timestamp. Gaps require an explicit problem. Facts are adapter
projections of the returned data, not text/lemma inference. Generic code verifies
the contract and provenance; it cannot prove that an external source told the truth.

Adapters must honor cancellation and deadlines, use the invocation identity for
external idempotency where supported, and report uncertain effects honestly.
Synchronous effectful source handlers are rejected. Pure reducers may execute
in a worker thread; cancellation cannot forcibly terminate arbitrary Python
thread code, so reducers must not perform external effects.

## 3. Pagination, retry and partial results

There is no maximum-page or maximum-target truncation setting. Collection
continues until the source ends, fails, cycles its cursor or reaches the execution
deadline. Repeated cursors produce a partial/failed outcome. A later-page failure
preserves earlier pages and cannot claim complete evidence.

For a paginated tool, register a pure function of kind `reducer` whose input
schema accepts `{"pages": [full_page_value, ...]}` and whose output schema
equals the tool's output schema. Bind it in
`AcquisitionPolicy.page_mergers` as `tool_id → function_id`. The reducer must
belong to a capability authorized by the plan. Domain registration owns
combination semantics; the runtime does not guess how to merge arbitrary JSON.

Automatic retry is allowed only when all of these hold:

- The tool is an idempotent read.
- The adapter explicitly returned an error with no partial raw value.
- Its problem is retryable and the code appears in the declared retry policy.
- Attempts and the existing execution deadline permit another try.

Retry attempt reports are retained. Unknown exceptions/timeouts are not converted
into retry permission. Mutations are not automatically retried; unsupported
mutation pagination is an uncertain effect. A cancelled/unknown operation leaves
its durable started claim for reconciliation.

One failed target/path does not satisfy or overwrite another. A shared
deduplicated source call can complete a successful path while leaving its missing
path incomplete. Raw-page completion and evidence-requirement completion are
separate facts.

## 4. Evidence identity and retention

The canonical coverage key remains `(target_id, data_path, time_window)`.
Requirement identity, accepted statuses, freshness and mandatory/optional policy
remain in the plan. Missing explicit observations become unresolved rather than
being inferred from a successful HTTP/tool status.

Freshness uses the oldest fragment timestamp and the earliest declared expiry,
bounded by catalog freshness policy and the requirement's maximum age. Future
timestamps are rejected. Stale/truncated/failed observations cannot satisfy live
obligations. Explicit absence/not-applicable satisfies only a plan that accepts it.

| Retained artifact | Meaning |
|---|---|
| Source page | Complete adapter page, raw value and explicit typed facts. |
| Collection receipt | Ordered page references and whether pagination completed. |
| Tool raw output | Complete single-page value or registered multi-page reduction. |
| Evidence projection | Lossless typed fragments for one exact requirement, with raw provenance. |
| Evidence index | Discoverable collection/output/projection references for downstream owners. |
| Action receipt | Existing Stage 7 recipe outputs, reducers and renderers, retained through the same store. |

The index is included in the step's raw references; a composer can discover
projections without replacing original provenance. Projections here are typed
evidence, not token-budget summaries. Stage 9/10 model-facing packing must read
these references and keep raw values unchanged.

A typed collection target proves an aggregate at that collection's scope.
It is not proof that every collection member was checked. Member-level requests
must have explicit member identities/requirements. No implicit membership
expansion, target sampling or aggregate-to-member coverage claim is introduced.

## 5. Storage and operation journal

`prepare_acquisition` requires an explicit absolute directory. It creates:

- `evidence.sqlite3`: immutable scoped artifacts and idempotent retention records.
- `tool-operations.sqlite3`: invocation claims/results and approval ownership.

Both use SQLite WAL, transactions, `synchronous=FULL`, an explicit busy timeout
and separately closed connections. Successful retention returns a content-bound
reference. Reusing a retention operation with different data is rejected.
Reads verify scope, all stored reference metadata and the payload fingerprint.

`read_part` returns exact Unicode-character slices with explicit offsets and
total length. It does not change stored content. It currently validates/loads
the complete artifact before slicing; it is not a streaming database reader.
No retention TTL, garbage collection or silent size eviction is implemented.

This is durable local storage for processes sharing the same local files,
not a distributed database. Resource semaphores/single-flight are process-local;
cross-process duplicate effects are blocked by the journal rather than joined.
A supplied scope is a trusted internal service argument, not authentication.
Public access must go through the authority-owning caller.

Artifact and operation stores are separate transactions. A crash after retention
and before journal completion can leave retained artifacts plus a started
operation. This deliberately requires reconciliation; it does not imply that
an external mutation was rolled back or delivered exactly once.

Approval ownership binds one approval ID to one execution operation key and plan
digest. Nested mutations in that execution have separate invocation claims.
The same approval cannot start a second execution. Replay of a completed exact
invocation returns its receipt; changed requests and uncertain prior outcomes
are rejected.

A journal replay is operation idempotency, not a cross-turn freshness cache.
The engine re-evaluates evidence freshness at round completion. A new planned
refresh has a new operation identity. Stage 8 does not introduce speculative
reuse of live results across unrelated turns.

## 6. Scheduling and current authorization

Default `config/v2/acquisition.json`:

| Setting | Default |
|---|---:|
| Global source/retrieval concurrency | 16 |
| Unconfigured resource-lane concurrency | 4 |
| Monitoring lane | 8 |
| Network / storage / retrieval lanes | 4 each |
| Per tenant/lane/target concurrency | 1 |
| SQLite busy timeout | 5,000 ms |

The plan's own concurrency and deadline remain additional bounds. Slots are
released on failure/cancellation. Waiters count toward semaphore lifetime;
cleanup cannot create a parallel replacement lock for the same resource.
Single-flight is scoped by the complete request fingerprint. One cancelled
waiter does not cancel another; departure of the last waiter cancels and drains
the source task. These settings govern resource pressure, not evidence scope.

`CurrentAuthorityPort.current(scope, actor_id)` supplies a fresh trusted
`PlanningAuthority`. Checks cover actor/scope/catalog, validity, engine,
consultation level, capability ownership, target identities, permission closure,
internal child tools, mutation permission and declared argument target binding.

Authorization is rechecked before joining/replaying, after waiting for resources,
before page calls/retries and after calls. Revocation blocks further authorized
output. Effects already performed externally are not undone by a later revocation.

## 7. RAG and memory boundary

Only explicit plan retrieval IDs call the injected `PlannedRetrievalPort`.
The broker checks current grants, declared source authority/input schema,
request/scope binding, timestamps and retained artifact references.

Documentation/historical/unverified knowledge remains in `KnowledgeBundle`.
Style-only sources remain in the style field. Neither becomes a live evidence
observation. Required authoritative retrieval failure blocks completion; optional
failure is disclosed. Missing retrieval implementation is an explicit error.

Stage 11 implements [registered retrieval and local indexes](knowledge.md), with
optional explicitly injected embeddings. No live embedding endpoint is selected.
Memory snapshots pass through the engine unchanged; Stage 10 owns L1/L2/L3 and
Stage 9 owns the single A–F prompt assembly and model-size boundary.

## 8. Construction and code map

```python
services = prepare_acquisition(
    catalog,
    directory=explicit_absolute_directory,
    authority=current_authority_provider,
    policy=acquisition_policy(config_path),
    retrieval=optional_planned_retriever,
)
engine = prepare_engines(
    catalog,
    acquisition=services.broker,
    tools=services.tools,
    artifacts=services.artifacts,
    policy=engine_policy(engine_config_path),
)
```

The caller must explicitly register real source adapters and inject clients,
authority and paths. Importing packages does not open storage or start services.

| File | Responsibility |
|---|---|
| `src/nerdush/contracts/acquisition.py` | Eight new wire roots, source facts, artifact reads, current-authority and retrieval ports. |
| `src/nerdush/context/broker.py` | Planned batches, grouping, bounded workers, exact outcomes and retrieval separation. |
| `src/nerdush/tools/runtime.py` | Source ABI, page/retry loop, retained results and action-tool port. |
| `src/nerdush/tools/authority.py` | Current grant and target/permission/effect checks. |
| `src/nerdush/tools/scheduling.py` | Resource lanes, plan/target slots and cancellation-aware single-flight. |
| `src/nerdush/tools/journal.py` | Atomic invocation claims, immutable completion and approval ownership. |
| `src/nerdush/evidence/service.py` | Explicit fact validation, freshness, receipts/projections/index and truthful coverage. |
| `src/nerdush/evidence/store.py` | Scoped SQLite retention, integrity verification and full/chunk reads. |
| `src/nerdush/app/acquisition.py` | Explicit composition and acquisition configuration. |
| `tests/acquisition/` | Actual SQLite/Broker/runtime/graph integration with controlled source/authority/retrieval adapters. |

New versioned roots are `AcquisitionPolicy`, `ToolExecutionRequest`,
`SourcePageRequest`, `SourcePage`, `CollectionReceipt`,
`EvidenceProjection`, `EvidenceIndex`, and `ToolExecutionResult`.
All 44 existing root schema fingerprints are unchanged; the total is 52.

## 9. Acceptance boundary

The tests exercise complete 328-target acquisition with zero model tool-call
budget, full multi-page data, large payloads, coalescing, current revocation,
scope/schema/freshness rejection, known retries, unknown outcomes, cancellation,
durable replay, approval ownership and the actual common graph/Action DSL.

They use controlled source/authority/retrieval adapters and temporary storage.
They do not establish real monitoring/network service behavior, external
idempotency, provider answer quality, V1 parity or a running V2 application.

The next stage is Stage 9: final composition and answer validation. It requires
separate user authorization after the Stage 8 report.
