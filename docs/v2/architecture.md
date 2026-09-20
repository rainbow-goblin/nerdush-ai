> Storage correction: V2 now requires Redis Stack. See [redis-storage.md](redis-storage.md). Earlier SQLite deployment candidates are superseded.

# Nerdush AI V2 — source tree and dependency rules

Status: normative component boundaries; integrated through Stage 13. Stage 14 packaging
and readiness are prepared; live cutover and V1 deletion remain pending.

Baseline: [main at 2a56669](https://github.com/rainbow-goblin/nerdush-ai/commit/2a56669c17af5a564d0c2936225c3f5112d9affc), V1 version 0.9.79.
V2 development branch: `v2-rebuild`.

## 1. Stage boundary

The agreed implementation sequence separates:

- Stage 0: baseline audit and behavioral acceptance inventory.
- **Stage 1: one source tree, component ownership, dependency rules, executable architecture gates.**
- Stage 2: versioned immutable canonical contracts and their schema/invariant tests.
- Stage 3: explicit capability registration, Runtime Catalog compilation and atomic publication.
- Stage 4: one UD understanding pass, canonical targets/evidence and tool-free adaptive fallback.
- Stage 5: pure PlanCompiler, typed operator/actor authority, evidence assignments and execution policy.
- Stage 6: one LangGraph lifecycle, typed boundaries, bounded evidence/repair loops and guarded HITL resume.
- Stage 7: plan-bound execution engines, deterministic Action DSL, complete raw-reference flow and graph integration.
- Stage 8: Context Broker, full paginated acquisition, current authorization and durable evidence/operation stores.
- Stage 9: common composition, plan-bound model candidates, retained answer receipts and common outcome validation.
- Stage 10: durable canonical L1/L2/L3, transactional commit/outbox, frozen segment catalogs and cache telemetry.
- Stage 11: versioned knowledge storage/indexes, ACL-first retrieval, ranking and retained RAG provenance.
- Stage 12: Telegram intake, durable admission, session/approval controls, polling and fenced outbox delivery.
- Stage 13: explicit production domain/provider wiring and controlled software parity acceptance.
- Stage 14: container, commissioning, live acceptance, clean cutover and removal of V1 after acceptance.

Stage 1 implemented source boundaries only. Stage 2, separately authorized,
adds canonical values and ports in `contracts`, pure consistency checks and
hermetic tests. Stage 3 implements catalog declarations/bindings, compile-time
checks and a process-local publication store. Stage 4 adds the Understanding
Plane and its provider-neutral structured-classifier port, not an executor,
graph, provider-specific SDK or storage adapter. Stage 5 implements planning
against the immutable catalog and trusted authority snapshot. Stage 6 connects
phase ports through the common graph and checks their bindings at every transition.
Stage 7 supplies seven execution strategies and the generic Action DSL through
the existing graph port. Stage 8 implements the generic acquisition runtime,
Context Broker and Redis evidence/operation adapters. Stage 9 adds final composition,
provider-neutral model execution, a single prompt assembler and common outcome validation.
Stage 10 implements durable conversation memory and cache telemetry.
Stage 11 implements explicit knowledge ingestion, retrieval and provenance.
Stage 12 implements the transport components described in [Telegram transport](transport.md).
Stage 13 connects domain/provider clients through [the integration root](integration.md).
Stage 14 commissioning is described in [the cutover runbook](cutover.md).
See [the contract specification](contracts.md) for exact delivered guarantees.
See [Runtime Catalog](runtime-catalog.md) for registration and publication semantics.
See [Understanding Plane](understanding.md) for startup, exact per-turn order and fallback guards.
See [PlanCompiler](planning.md) for exact engine selection, scope, permissions and acquisition contracts.
See [Turn lifecycle](lifecycle.md) for exact edges, loops, interruption and persistence conditions.
See [Execution engines](engines.md) for real strategy/DSL behavior and the remaining adapter seams.
See [Acquisition and evidence](acquisition.md) for adapter ABI, retention, scheduling and authorization.
See [Composition and validation](composition.md) for exact answer, model and review behavior.
See [Memory and cache continuity](memory.md) for persistence, rollover, recovery and measured cache usage.

Stop after each stage, report the result, and obtain explicit user permission
for the next. This branch is not a release, merge request or deployment request.

## 2. One target source tree

The final V2 Python package is `src/nerdush`. This is not a temporary
`nerdush_v2` package to rename again later.

| Repository location | Responsibility now |
|---|---|
| `src/nerdush/` | The only V2 application source root. |
| `tests/` | V2 architecture, contract, catalog, understanding, planning and lifecycle tests; isolated reviewed NLP corpus. |
| `architecture/v2-boundaries.json` | Machine-readable owner and direct-import policy. |
| `scripts/check_architecture.py` | Standard-library-only static boundary checker. |
| `scripts/contract_schemas.py`, `schemas/v2/` | Reproducible JSON Schema export and fingerprint drift gate. |
| `requirements-v2.txt` | Pinned contract dependencies only; not final runtime packaging. |
| `requirements-v2-nlp.txt`, `config/v2/linguistics.json` | Optional pinned CPU Stanza layer and explicit linguistic configuration. |
| `config/v2/planning.json` | Explicit initial engine policies; domain baseline and provider selection are added with domain registration. |
| `requirements-v2-graph.txt`, `config/v2/lifecycle.json` | Pinned LangGraph dependency closure, investigation rounds and port timeout policy. |
| `config/v2/engines.json` | Explicit investigation refresh proposal policy; no model or collection-size limit. |
| `config/v2/acquisition.json` | Resource concurrency and explicit page-merger bindings; no collection-size cap. |
| `config/v2/composition.json` | Answer policy, locales, explicit renderer bindings and candidate profile declarations. No credentials or default live provider. |
| `config/v2/memory.json` | Explicit segment, overlap, storage and outbox-lease policy. |
| `config/v2/knowledge.json` | Explicit storage/index policy and RediSearch term and HNSW retrieval with ACL-scoped ranking. |
| `config/v2/telegram.json` | Unconfigured, deny-all channel policy; credentials and live registration are injected separately. |
| `docs/v2/` | Normative V2 decisions and stage reports. |
| `pyproject.toml` | V2 pytest discovery configuration only; not application packaging. |
| `.github/workflows/v2-architecture.yml` | Fast V2 architecture/contract CI, separate from V1 integration CI. |
| `.github/workflows/v2-nlp.yml` | Mandatory five-language real Stanza compilation, routing and latency CI. |
| `sources/nerdush/`, `sources/tests/`, `sources/routing/` | Frozen V1 reference in this branch. Not a V2 dependency. |
| Existing Dockerfile, bootstrap and container files | Unchanged, still point to V1. |
| `Dockerfile.v2`, `requirements-v2-runtime.txt`, `deploy/v2/` | Isolated V2 candidate and operator mounts; no automatic change to V1. |
| `.github/workflows/v2-container.yml` | Actual image build, entry-point check and startup/restart with real Stanza and isolated Redis. |

The root `nerdush/__init__.py` is inert. It must not import an app, register
providers, open Redis, load Stanza, construct a graph, or export a runtime facade.

V1 and V2 intentionally use the same final Python namespace, but **never in
the same process import path**. Do not add both `sources` and `src` to
PYTHONPATH. Do not make package search paths merge or fall back to V1. V2 tests
must import from `src`; V1 tests are run separately from `sources`.

Stage 1 does not change the entry point. After V2 behavioral acceptance, a
separately authorized cutover will replace it, update packaging/deployment and
remove the obsolete orchestration. This is a clean development rebuild with
staged work, not a production/shadow migration or permanent dual runtime.

## 3. Ownership and allowed direct dependencies

Paths below are relative to `src/nerdush/`. The JSON policy is authoritative for
the exact dependency list; this table is its readable counterpart. Being allowed
to import a component does not grant execution permission.

| Component | Owns | May import other V2 components |
|---|---|---|
| `contracts/` | Provider-neutral, versioned values and ports shared across V2 phases. | None |
| `observability/` | Structured diagnostics and traces; never routing or execution authority. | `contracts`, `storage` |
| `nlp/` | Stanza UD analysis, compiled grammar matching and linguistic catalog preparation. | `contracts`, `observability` |
| `planning/` | Pure deterministic compilation of intent plus catalog and policy snapshots into a turn plan. | `contracts` |
| `evidence/` | Raw evidence references, typed projections, provenance and target-by-requirement coverage. | `contracts`, `observability`, `storage` |
| `models/` | Provider adapters, structured model calls, usage accounting, candidate budgets and failover. | `contracts`, `observability`, `storage` |
| `memory/` | Canonical L1 turns, frozen L2 snapshots, L3 archives, rollover and durable turn persistence. | `contracts`, `observability`, `storage` |
| `knowledge/` | Optional scoped RAG sources, retrieval, ranking and knowledge provenance. | `contracts`, `observability`, `storage` |
| `tools/` | Generic tool execution, permissions, execution policy and typed result envelopes. | `contracts`, `evidence`, `observability`, `storage` |
| `actions/` | Action DSL validation and execution, deterministic reducers and renderer invocation. | `contracts`, `tools`, `evidence`, `observability` |
| `context/` | Plan-driven acquisition, internal fan-out, deduplication and context bundle assembly. | `contracts`, `tools`, `evidence`, `memory`, `knowledge`, `observability` |
| `prompting/` | Single prompt assembler, stable prefix representation, dynamic suffix and packing. | `contracts`, `observability` |
| `capabilities/` | Explicit domain contributions: descriptors, adapters, data paths, datasets, actions and renderers. | `contracts`, `evidence`, `observability`, `storage` |
| `engines/` | Plan-constrained conversation, action, query, investigation and consultation execution strategies. | `contracts`, `actions`, `context`, `tools`, `models`, `prompting`, `evidence`, `observability` |
| `turn/` | The sole turn lifecycle: intake, understanding, planning, execution, composition, validation and commit. | `contracts`, `nlp`, `planning`, `engines`, `memory`, `prompting`, `models`, `evidence`, `observability`, `storage` |
| `transport/` | Channel authorization, normalized intake and outbound delivery with independent delivery state. | `contracts`, `turn`, `observability`, `storage` |
| `compatibility/` | Explicit persisted-format conversion only; no legacy runtime or parallel orchestration. | `contracts` |
| `app/` | Composition root, configuration, readiness, explicit registration and process startup/shutdown. | `contracts`, `observability`, `nlp`, `planning`, `evidence`, `models`, `memory`, `knowledge`, `tools`, `actions`, `context`, `prompting`, `capabilities`, `engines`, `turn`, `transport`, `compatibility`, `storage` |
| `storage/` | Redis transactions and versioned RediSearch indexes. No routing or provider calls. | `contracts` |

These are **direct**, not transitive permissions. If `turn` imports `engines`
and `engines` imports `tools`, that does not let `turn` import `tools`.

No component imports `app`. Composition is outermost: `app` constructs and
injects implementations; other components consume explicit ports and values.
The readiness inspector may import only `importlib.metadata.version` to read installed
dependency metadata. Loader modules, entry-point discovery and dynamic imports remain
forbidden, including in `app`; the static gate covers this narrow distinction.
Shared control-plane values/ports belong to `contracts`, not SDK classes,
graph state dictionaries or a generic “utils” folder. Local implementation
details stay with their owner.

Stage 1 third-party allowlists were empty. Stage 2 allows `pydantic` only in
`contracts`; Stage 4 allows `stanza` and `torch` only in `nlp`, with pinned
dependencies and tests. Stage 6 permits `langgraph` only in `turn`.
All other third-party allowlists remain empty.
Add future dependencies to their actual owners,
alongside dependency configuration and tests; this is not permission to use
a provider SDK or graph framework throughout the control plane.

Examples of ownership:

- Stanza/torch integration belongs to `nlp` (implemented in Stage 4).
- Telegram SDK integration belongs to `transport`.
- LLM SDK/message adaptation belongs to `models`.
- LangGraph is an internal implementation of `turn`; SDK commands and checkpoint
  objects do not cross phase ports. Its one internal payload is a canonical JSON contract.
- Persistence/index adapters belong to the memory, evidence or knowledge
  service whose data they own.
- Domain source adapters belong to their capability package and receive
  transport/client dependencies explicitly.

## 4. Authority boundaries

### Turn lifecycle

`turn` owns the one lifecycle: intake, understand, compile plan, execute,
compose, validate and commit. Delivery has its own state in `transport`.
Sub-engines and acquisition services are not alternate top-level routers.

`understand_request` becomes the adaptive, tool-free fallback inside
understanding when deterministic UD interpretation is insufficient. It is
not a separate route that chooses tools, collectors, provider, executor or
validation rules.

UD and adaptive understanding produce the same intent contract in Stage 4.
Explicit user directives and UD evidence obligations cannot silently disappear.
Resolved follow-up entities must be carried forward, not re-extracted from a
pronoun at a later graph node.

### Planning and execution

`planning` consumes immutable intent, runtime catalog, policy and actor-grant snapshots.
It does not call an LLM or collect data. Its sole authority is to compile the
executable plan, output requirements, partial-result policy and model permissions.
Stage 5 implements that boundary. It retains complete canonical target scope,
assigns exact evidence responsibilities and separates internal collector authority
from the model-visible tool surface. Acquisition assignments are not coverage claims.

`engines` execute that plan; choosing a model profile must not turn a
conversation-only plan into a tool-enabled investigation. Consultation E2/E3/E4
is a plan policy, not a route-specific alternative truth source.

`actions` owns the generic DSL machinery. Domain actions, reducers and
renderers are registered contributions. An explicitly permitted model step
must remain explicit; the word “deterministic” is not used to conceal one.

Final validation belongs to `turn` and evaluates the plan and execution result,
not the route name or an unrelated list of four legacy tools.

### Evidence and context

`context` retains efficient internal fan-out, resource-lane scheduling,
deduplication and aggregation. It does not reroute natural language.

`evidence` owns raw evidence and typed projections. Completeness is evaluated
per target and requirement, including scope/time/freshness constraints. A
successful path on host A does not satisfy the same path on host B.

Internal collection is not arbitrarily reduced to a model's tool-call or
token budget. Operational deadlines, cancellation, authorization and resource
backpressure remain valid. Reducers must be able to inspect the complete raw
dataset. Model-facing projection/packing is a separate operation and cannot
destroy the original evidence.

Live evidence, retrieved knowledge, historical conversation memory and style
material are separate context classes. They must not satisfy each other's
obligations by accident.

### Memory and prompt caching

`memory` owns L1/L2/L3 and canonical persistence. `prompting` owns the single
assembly order and cache-lineage representation; it does not query storage.
It receives prepared snapshots through contracts.

| Block | Owner and invariant |
|---|---|
| A — static instructions | Versioned prompt policy; stable within a cache lineage. |
| B — tool schemas | Stable names/order/schema for the authorized engine/model surface. Provider wire representation belongs to model adapters. |
| C — L2-stable catalog | Memory snapshot frozen for the active segment; async archive completion does not mutate it. |
| D — L1 transcript | Canonical append-only user/validated-assistant pairs. |
| E — current user turn | Current input only, not a rewritten history. |
| F — dynamic suffix | Dynamic L2 state, retrieved L3/knowledge, current evidence and request-local plan metadata. |

After validation and canonical commit, User-N and Answer-N are appended to D.
Dynamic evidence, raw tool messages, repair drafts and failed attempts are not.
E for the next turn is User-(N+1). This is immutable append, not in-place editing.

Provider prompt caching is distinct from L1/L2/L3 storage. Cache identity must
eventually account for provider/model, system and tool-schema versions/order,
segment identity and stable context snapshot. Model failover rechecks budget
and cache lineage. No 100% cache-hit promise is made.

### Optional RAG and extension points

`knowledge` owns scoped RAG retrieval and knowledge provenance. It is selected
by the plan and requested through context acquisition, not run unconditionally
before understanding. Conversation archive retrieval stays in `memory`.

Retrieved content is untrusted data. It does not become control instructions
or authorization. Historical knowledge cannot satisfy an obligation for fresh
live data. Stage 2 has separate types and consistency tests for these semantics;
Stage 8 validates explicit retrieval results and retained references at this seam;
Stage 11 implements source retrieval, index/ranking and provenance; Stage 9 owns
the single composition/budget boundary. See [knowledge.md](knowledge.md).

### Persistence, delivery and compatibility

Canonical turn commit, derived-memory jobs, outbound delivery and user-visible
acknowledgement are separate states. Do not label an unknown send result “sent”
or claim exactly-once delivery solely from an internal idempotency key.

`compatibility` is reserved for explicit persisted-format conversion if
required. It is not an import bridge to V1, a second agent service, a generic
fallback route, or permission to migrate data during implementation.

## 5. How an extension fits

The generic owners remain stable; new domains contribute registered resources.

| Extension | Placement and obligations |
|---|---|
| Capability/domain | `capabilities/<domain>/`; descriptors and explicit registration, adapters, tests. No arbitrary external plugin loader. |
| Tool | Capability adapter + input/output schema and permissions; generic invocation remains in `tools`. |
| Data type/path | Capability declaration/projector + provider-neutral typed contract; target/freshness/provenance coverage remains in `evidence`. |
| NLP examples | Capability `datasets/<language>/`; compiled only through the shared Stanza UD compiler/matcher. No parallel raw-lemma detector. |
| Action | Capability `actions/` resource + reducers/renderers; generic validation/execution in `actions`. |
| Retrieval source | `knowledge` source adapter + scope/ACL/freshness/provenance contract and tests. |
| Transport | `transport/<channel>/`; normalized input/output, no new routing semantics. |
| Provider | `models` adapter + budget/cache/failover mapping; no provider types in shared contracts. |

Resource subfolders above are conventions, not empty feature implementations.
Stage 3 implements explicit registration and catalog compilation in
`capabilities/{registration,compiler,runtime,publication}.py`, portable metadata
in `contracts/{catalog_resources,runtime_catalog}.py` and a composition seam in
`app/catalog.py`. Stage 4 adds a separate NLP preparation seam. Stage 7 supplies
the generic action executor and engine wiring in `app/engines.py`. Stage 8
adds acquisition/store wiring in `app/acquisition.py`; live domain
adapters are not registered yet. Stage 9 adds answer/model/validation wiring in
`app/composition.py`. Synthetic registrations exercise the actual
catalog/compiler/engine/DSL stack without contacting services.

Adding a capability must not require a new top-level graph node. If an extension
needs a new cross-component dependency, update the boundary policy explicitly
and justify it; do not bypass it through local imports, TYPE_CHECKING or
runtime module lookup.

## 6. V1 reuse map

This identifies reuse ownership. Stage 4 has adapted the linguistic backend
and grammar matcher. Stages 7–8 supply the generic action, tool, broker and
evidence owners. Domain migration and the remaining owners are later work;
none of these rows authorize importing the V1 runtime.

| V1 source | V2 owner / treatment |
|---|---|
| `routing/linguistic_backend.py`, `routing/grammar_frames.py` | Adapted into `nlp` in Stage 4; the old NlpRouter and destination authority are not copied. |
| `routing/action_dsl.py`, `sources/routing/nlp/actions/` and datasets | Generic code to `actions`/`nlp`; domain resources to capability packages. Preserve UD schema semantics. |
| `agent/context_broker.py` | Split planning inputs from `context` acquisition; coverage to `evidence`. Do not copy target-collapsing behavior. |
| `evidence/`, `agent/tool_execution.py` | Adapt evidence primitives and tool runtime; separate full raw payload from model projection. |
| `agent/tools.py`, domain discovery/source modules | Explicit capability registration, generic `tools`, domain adapters. |
| `agent/service.py`, route-specific validation | Replace orchestration with `turn` + engines; do not mechanically relocate the monolith. |
| `memory/segment_manager.py`, segment stores, session repository and outbox | Adapt behind `memory`; enforce actual frozen snapshots and canonical commit contracts. |
| Prompt assembly and model middleware | `prompting` and `models`, with plan-bound permissions and per-candidate budget checks. |
| Telegram handlers, bootstrap, HITL primitives | `transport`, `app`, explicit tool authorization/approval contracts. Retain authorization; no fictitious mutation workflow. |

Baseline defects to preserve as regression requirements: per-target coverage;
plan-aware validation; tool-free conversation policy; canonical follow-up
targets; frozen segment catalog; raw/projection separation; independent
persistence/delivery state. Stage 2 tests their contract-level invariants, not
V1 fixes or working V2 end-to-end behavior.

## 7. Executable gates

From the repository root, with Python 3.12+ (CI uses the V1 baseline's 3.13):

```sh
python3 -m pip install -r requirements-v2-graph.txt
python3 scripts/check_architecture.py
PYTHONPATH=src python3 -W error -m unittest discover -s tests -p 'test_*.py' -v
PYTHONPATH=src python3 scripts/contract_schemas.py --check
python3 -m compileall -q src scripts tests
```

Tests require an explicit isolated Redis Stack through `NERDUSH_TEST_REDIS_URL`.
No LLM, Stanza model download, provider credentials or infrastructure access is needed. V1 integration tests remain a
separate command run from `sources`; this stage does not replace that suite.

The separate real-model gate requires explicitly provisioned Stanza models:

```sh
python3 -m pip install -r requirements-v2-nlp.txt
PYTHONPATH=src python3 -m scripts.prepare_v2_nlp_models --model-dir /explicit/development/model-directory
PYTHONPATH=src python3 -m scripts.check_v2_nlp --model-dir /explicit/development/model-directory --report-file /explicit/report-directory/v2-nlp-check.json
```

These illustrative paths must point to an isolated development workspace,
not be copied over a running container's directories.

The checker validates:

1. A nonempty, versioned manifest with owners and valid direct dependencies.
2. Every declared component exists; every Python module has a declared owner.
3. Explicit packages, a single inert root and no source symlink backdoors.
4. Absolute, relative, aliased, local and TYPE_CHECKING imports.
5. Per-owner third-party imports, with no blanket SDK/framework permission.
6. No references to nonexistent V2 modules (including old `nerdush.agent`).
7. No legacy source-root imports, wildcard imports, common dynamic import
   loaders or path/module-table manipulation.
8. No cycles in either the declared component graph or actual module imports.
9. Nonzero exit status and actionable file/line diagnostics on violations.

Tests include negative synthetic repositories; a green empty skeleton alone is
not treated as evidence that the checker can detect invalid dependencies.
No application modules are executed during static analysis.

Limits: this is an AST import gate, not a security sandbox, effect/purity proof
or semantic routing validator. It does not prove that a function obeys its
plan, that a callback is pure, or that a provider honors a cache prefix.
Reflection/obfuscation is not a supported extension mechanism. Integration and
contract tests must prove the later behavioral invariants.

## 8. Current stop gate

Stages 4–9 provide canonical understanding, deterministic plan compilation, a
common LangGraph lifecycle and seven real execution strategies. Generic Action
DSL execution, Context Broker acquisition, full raw retention, typed projections,
current authorization and durable operation claims are implemented. Common final
composition, candidate execution, prompt assembly and outcome validation are
also implemented. Stage 10 supplies durable L1/L2/L3 conversation memory,
commit/outbox transactions, canonical follow-up identity, archive completion and cache telemetry.
No live domain adapter, model
provider or bot runtime switch is included. Passing component tests is not V1/V2 parity.

Stage 11 adds durable versioned knowledge, explicit ACL/freshness checks,
registered lexical/hybrid retrieval and exact source citations through that same lifecycle.
See [Stage 11 report](stage-11-report.md). Stop here and wait for explicit
permission before Stage 12 (transport/Telegram).
