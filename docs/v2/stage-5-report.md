# Nerdush AI V2 — Stage 5 report

## Scope and status

Authorized scope: **Stage 5 — PlanCompiler only**, following the user's
explicit continuation after Stage 4. Branch: `v2-rebuild`.
Stage 4 base: `78d84602c3d6f168469ca35b859ffdaaf40f7c42`.
Main/V1 baseline: `2a56669c17af5a564d0c2936225c3f5112d9affc`, version 0.9.79.

Implementation and local gates are complete. GitHub verification is pending;
this report will record the tested source revision and results before the stage
is declared complete. Stage 6 is not authorized.

## Delivered behavior

- One pure compiler maps canonical meaning to the seven engine families, with
  explicit E2/E3/E4 variants and no default or silently downgraded consultation.
- Exact input/intent/memory/catalog/policy/actor bindings, full canonical target
  grants, validity metadata, immutable serializable plans and reproducible IDs.
- Data-driven per-target baselines, preserved user/UD requirements, exact
  target/path/window acquisition ownership, schema-validated collector bindings,
  provider selection and explicit optional gaps.
- Action-owned evidence avoids duplicate prefetch. Root action order is
  preserved; nested DSL, schemas, handlers and tool permissions are checked as
  catalog dependencies without execution.
- Deterministic dependency waves; raw collection is independent of LLM tool
  and token budgets. The regression matrix preserves all 328 requested targets.
- Separate model-visible high-level tools and internal execution authority.
  Nested mutations require operator and actor authority and still require HITL.
- Typed RAG requests remain independent of live evidence and cannot turn style
  material into required authoritative knowledge.
- Common validation and persistence policies preserve exact coverage, raw
  provenance, requested output, canonical history and separate delivery state.
- Strict policy configuration, three additional wire roots and no changes to
  the previous 23 JSON Schema fingerprints.

Detailed implementation, conditions, failure behavior, component locations and
limitations: [planning.md](planning.md).

## Verification

Local environment: Python 3.12.14, Pydantic 2.13.5. All tests use synthetic
registrations and failing handler spies; no live infrastructure/provider calls.

| Gate | Result |
|---|---|
| Full isolated V2 suite, warnings as errors | PASS: 385 tests; no skips. |
| Stage 5 regression suite | PASS: 68 tests covering engine/action golden cases, scope/windows, authorization, waves, extensions, model visibility, RAG and portable plan rejection. |
| Previous stages | All 317 existing tests retained. |
| Architecture/import/cycle gate | PASS: 60 V2 modules; no dependency cycles. Planning imports contracts only. |
| Versioned schema gate | PASS: 26 roots; all original 23 fingerprints unchanged. |
| Bytecode compilation | PASS: src, scripts and tests. |
| Local Stanza execution | Not run: models/PyTorch are unavailable locally. The existing mandatory real-model GitHub gate is retained. |
| GitHub fast CI / real Stanza CI | Pending source publication; results to be recorded below. |

The fast workflow also watches `config/v2/planning.json`; changing operator
policy alone cannot bypass its regression suite. No NLP thresholds, corpus
coverage or real-model workflow gates were relaxed.

## Decisions and limits

1. Added `nerdush.turn-plan/v2` rather than altering the existing plan wire
   schema. No implicit downgrade or unversioned field drift.
2. Planner construction pins catalog and policy; per-turn input includes a
   trusted `PlanningAuthority`. A grant is not a mutation approval. Grant expiry
   is checked against intake time and must be rechecked at execution time later.
3. Generic `x-nerdush-bind` metadata drives acquisition arguments. The compiler
   does not guess hostname fields, parse text, or contain domain-specific paths.
4. Declared action evidence creates acquisition responsibility, not a successful
   coverage claim. Later exact-window/provenance validation remains mandatory.
5. RAG has separate typed requests so conversation knowledge retrieval does not
   grant infrastructure tools. Actual retrieval remains a later component.
6. The checked-in policy is an explicit initial scaffold. Domain baselines and
   preferred providers remain empty until live domain contributions are migrated;
   tests supply synthetic domain policy. Symbolic model classes are not yet bound
   to real providers. This stage is not live monitoring or complete bot parity.

## Reproduction

```sh
python3 scripts/check_architecture.py
PYTHONPATH=src python3 -W error -m unittest discover -s tests -p 'test_*.py' -v
PYTHONPATH=src python3 scripts/contract_schemas.py --check
python3 -m compileall -q src scripts tests
```

## Scope guard and stop

No V1 implementation, main branch, runtime entry point, release/version, Docker
build, deploy, restart, credentials, Redis or development-runtime data change is
part of Stage 5. No graph, engine execution, domain adapter, memory store,
provider-specific model adapter, RAG execution or delivery implementation was
started.

**Stop after Stage 5 and await explicit permission before Stage 6.**
