# Nerdush AI V2 — Stage 3 report

Date: 18 September 2026 (UTC).
Scope: Runtime Catalog and explicit capability registration framework.
Parent: Stage 2, `73aacfa4d3fd849fa2b276d64593ca40a425453a` on `v2-rebuild`.
Unchanged V1 baseline: `main@2a56669c17af5a564d0c2936225c3f5112d9affc`.

## Outcome

Stage 3 implements **discover → validate → compile → fingerprint → atomically
publish an immutable RuntimeCatalog**. Discovery is explicit monorepo
registration. There is no external Python plugin loader and no runtime switch.

See [runtime-catalog.md](runtime-catalog.md) for component locations, validation
rules, registration examples, fingerprint semantics and limitations.

## Delivered

- Portable resource declarations for capabilities, schemas, handlers, tools,
  permissions, retries, freshness, data types/paths, collectors, ordinary
  functions, reducers, renderers, deterministic actions, NLP datasets and
  optional read-only RAG collections.
- Explicit executable/schema bindings with metadata consistency checks;
  no registered handler is invoked during discovery or compilation.
- Global resource ownership, duplicate-ID rejection, missing-reference
  rejection, explicit cross-capability dependencies and cycle detection.
- Tool effect/retry safety and internal dependency permissions; hidden
  collector checks and grant/engine-filtered model surfaces.
- Typed action recipe checks and five-language synthetic NLP dataset coverage,
  placeholder and output consistency checks. No raw-lemma evidence mechanism.
- Immutable full catalog manifest, indexes and generation fingerprints; the
  Stage 2 planning snapshot is derived from full metadata rather than a
  separately maintained registry.
- Compare-and-swap publication with immutable reader generations. A failed
  build cannot publish a partial catalog or replace a valid generation.
- Extension tests showing a new provider for an existing path without edits
  to the base capability or top-level routing.
- Documentation, schema export/codec integration and isolated tests. No new
  third-party dependencies or relaxed architecture allowlists.

## Acceptance evidence

| Agreed criterion | Implementation and verification |
|---|---|
| Duplicate IDs fail before startup publication. | Every resource category and capability ID is checked; tests cover both same-owner and cross-owner collisions. |
| Missing tools/data paths cannot reach published runtime. | Explicit references are resolved against candidate-local indexes; invalid candidates fail before publication, leaving the prior generation unchanged. |
| Catalog publication is atomic. | One locked generation-reference swap with expected-digest validation; concurrent publishers, readers, stale writers and handler/metadata coherence are tested. |
| A capability can be added without changing the top-level graph. | Tests add a capability and an alternate collector through explicit registration only. No graph or router implementation is changed. |

## Local verification before commit

Environment: Python 3.12.14, Pydantic 2.13.5. No external services or credentials.

| Gate | Result |
|---|---|
| Architecture/import/cycle gate | PASS: 45 V2 modules, no dependency cycles. |
| Full V2 unittest suite, warnings treated as errors | PASS: 245 tests: 40 architecture + 129 existing contract tests + 76 catalog tests; no skips. |
| Wire fixtures | PASS: all 21 root types have exact encode/decode and fingerprint round trips. |
| Schema drift gate | PASS: 21 versioned contracts. All original 20 Stage 2 schema fingerprints are unchanged; one full catalog manifest is added. |
| Bytecode compilation | PASS for `src`, `scripts` and `tests`. |
| Side-effect isolation | Synthetic handler spies remain uncalled during compilation, validation and publication. |

Reproduce from the repository root with the pinned V2 dependencies installed:

```sh
python3 scripts/check_architecture.py
PYTHONPATH=src python3 -W error -m unittest discover -s tests -p 'test_*.py' -v
PYTHONPATH=src python3 scripts/contract_schemas.py --check
python3 -m compileall -q src scripts tests
```

The existing `V2 architecture and contracts` workflow independently repeats
these gates on the resulting commit with Python 3.13. This pre-commit report
does not predeclare its result; the per-commit Actions run is the CI evidence.
Historical V1 pytest results are not claimed as V2 runtime validation.

## Important design boundaries

1. A data path does not maintain a reverse list of providers. Collectors declare
   their output paths and the runtime derives the provider lookup. This avoids
   editing a core capability or creating cyclic dependencies for every extension.
2. The full manifest and compact planning snapshot are not competing registries.
   The snapshot revision hashes complete metadata. Use `RuntimeCatalog.fingerprint`
   consistently for generation identity; the wire manifest has a separate digest.
3. Generated schemas and supplied strict/frozen models stay bound together.
   Arbitrary remote schemas and Python import strings cannot supply runtime code.
4. Model visibility is separate from internal collection. Filtering a model's
   tool surface does not truncate raw data or limit internal collector fan-out.
5. Permission/effect declarations and permission closure are not actor
   authorization or approval execution. Future planners/executors must enforce them.
6. Publication atomicity is process-local. It is not Redis persistence, a
   distributed transaction, hot reload of arbitrary code or service readiness.

## Scope exclusions and honest limitations

- No V1 source/config/test edits, main merge, PR, release or version bump.
- No Docker build/deploy/restart, Redis, runtime data or credential operations.
- No actual monitoring capability migration; registrations in this stage's
  tests are synthetic. The V2 application is not runnable yet.
- No Stanza initialization, grammar-frame compilation, model download, NLP
  routing or adaptive understanding. Dataset validation is structural; the NLP
  digest identifies inputs, not a ready linguistic artifact.
- No PlanCompiler, graph, turn orchestrator, engine, action/tool execution,
  data acquisition, projection/reducer execution, provider adapter or RAG query.
- No prompt assembly, model-cache change, memory transaction, outbox or delivery.
- Dynamic action arguments require runtime schema validation; reference and
  addressability checks are not a complete static type/purity proof.
- Handler/custom-validator semantics depend on trusted code and accurate
  revision inputs; Python callable implementation bodies are not hashed.
- Catalog decoding is not authorization to publish metadata as executable code;
  full explicit local registration and compilation are still required.

## Stop gate

Stage 3 is ready for review. **Stop after the report and wait for explicit
permission before Stage 4.** Do not prepare or implement Stage 4, wire V2 into
the development container, or change data/runtime entry points at this checkpoint.
