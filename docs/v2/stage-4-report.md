# Nerdush AI V2 — Stage 4 report

Date: 18 September 2026 (UTC).
Scope: Understanding Plane only.
Status: **completed and verified; stopped before Stage 5**.
Parent: Stage 3, `a931dc6d7d029eaadd5d591fff2a8563517cc338` on `v2-rebuild`.
Verified source: `5fe5f70abd202e8a8b01fb68cdbacec3f86cbfed`.
Unchanged V1 baseline: `main@2a56669c17af5a564d0c2936225c3f5112d9affc`.

## Outcome and delivered scope

Stage 4 implements a single understanding boundary:
**TurnInput + MemorySnapshot + scoped identities + Runtime Catalog → one UD
analysis → one combined action/evidence matcher → IntentResolution**.
Insufficient meaning may use one tool-free structured `understand_request`
call, with validated output and explicit failure/clarification.

See [understanding.md](understanding.md) for component locations, exact call
order, guard conditions, extension rules, cache semantics and limitations.

Delivered:

- Retained, preheated Stanza pipelines for en/es/he/pt/ru, with the measured
  4 intra-op / 1 inter-op CPU policy and reviewed RU/HE lemma corrections.
- Canonical UDAnalysis conversion and supplied-analysis reuse without another
  parse. Actions, slots and evidence share one matcher invocation.
- Registered phrase compilation with typed slot annotations, mandatory
  self-match, model/input fingerprints, verified cache hit and atomic rebuild.
- Canonical asset/collection binding, alias ambiguity, protected markers and
  role-preserving multi-host arguments.
- Dependency- and clause-bound evidence matching; no separate raw-keyword/
  raw-lemma evidence detector and no cross-host evidence substitution.
- Strict schema validation for deterministic and model-suggested action
  arguments. Unrelated mentioned hosts are not automatically request scope.
- Preservation of UD/explicit requirements, explicit E2/E3/E4 and output
  policies. Parent identities must still be canonical; standalone requests
  cannot silently inherit old targets.
- A provider-neutral structured-classification client port with an empty-only
  tool surface. No executor, model profile or collector authority is granted.
- Explicit startup preparation/composition seam and isolated real-model CI.
- Two additional versioned wire roots; all 21 previous schema fingerprints
  remain unchanged.

## Decisions and deviations

1. Reused the reviewed Stanza adapter and v5 matcher mechanisms as owned V2
   modules. Did not copy NlpRouter or its execution-destination selection.
2. Tightened evidence matching from loose token combination to embedded
   dependency matching within an original UD clause/sentence, including
   clause-local polarity. Action guards retain full-utterance coverage.
3. Kept logical component boundaries: orchestration of understanding is in
   `turn`; linguistic work is in `nlp`; tool-free request formatting is in
   `models`; construction is in `app`; shared values/ports are in `contracts`.
4. Actual model/provider calls are not available in this stage. The adaptive
   path is executable against an injected client and tested with strict
   contract doubles. Provider-specific adapters remain later work.
5. Replayed 1,946 reviewed action phrases as frozen test data with source
   commit/blob provenance. Recipes and handlers in that catalog are inert;
   this is not domain action execution or a V1 runtime import.
6. No timing threshold was relaxed. Warm-up is explicit and outside the
   measured request samples; nearest-rank p95 uses 60 samples per language.

## Local verification

Environment: Python 3.12.14, Pydantic 2.13.5. No Stanza/PyTorch/models installed
locally; real-model validation runs separately on the GitHub runner.

| Gate | Result |
|---|---|
| Full isolated V2 suite, warnings as errors | PASS: 317 tests; no skips. |
| Stage 4 hermetic tests | PASS: 72 tests, including multilingual service behavior, exact one-pass/matcher, evidence scope, fallback rejection, follow-ups, real timeout, cache and warm-up. |
| Existing stages | PASS: all 245 Stage 1–3 tests retained. |
| Architecture/import/cycle gate | PASS: 55 V2 modules; no cycles or V1 imports. |
| Schema fingerprint gate | PASS: 23 roots; original 21 unchanged. |
| Bytecode compilation | PASS for src/scripts/tests. |
| Full frozen corpus assembly with controlled test parser | PASS: 1,956 rules, exactly 1,956 parses. This is not claimed as Stanza accuracy. |
| Side effects | Handler spies remain uncalled; no live services/provider credentials. |

## Real-model CI evidence and corrections

- Initial implementation: `5dae640a8d99a3e8c79e6c29130a77b61c47ad12`.
  Fast CI passed. The first real-model job failed to import test fixtures when
  the gate was invoked by file path.
- `9f6f7406d9526068fcaf7d881cbdb50b0031bda4` corrected that invocation to
  `python -m scripts.check_v2_nlp` and added an exact-invocation smoke test.
- [Real-model run 35298554278](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35298554278)
  passed all 1,956 compile-time and independent self-matches, with counts
  EN 416 / ES 392 / HE 403 / PT 394 / RU 351, and a verified cache hit.
  Preparation took 12.94 s and compilation 232.47 s on that runner.
  The route matrix then exposed a test-fixture error: a display label
  “all hosts” was supplied to the selector's Identifier schema. The canonical
  selector is now `monitoring.host_state`.
- The additional PT positive is drawn from the reviewed phrase corpus, not an
  unauthored synonym. No dataset coverage or self-match test was removed.
- Subsequent review added regressions for incidental mentions, removed parent
  identities, atomic guarded slots and sentence-final punctuation without
  accepting a hostname prefix inside a different FQDN.
- [Run 35299374820](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35299374820)
  at `f419b0b6c1d087884516228c069aee7dc6a05227` passed the full real-model gate:
  1,956 independent self-matches, 52 positive / 12 negative route checks,
  EN p95 189.16 ms and RU p95 170.61 ms. The final punctuation regressions
  were added afterward and checked again on their own source revision below.
- [Fast CI 35299776924](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35299776924)
  at `5fe5f70abd202e8a8b01fb68cdbacec3f86cbfed` passed all 317 tests,
  the 55-module architecture gate and the 23-root schema gate on Python 3.13.

### Final real-model result

[Run 35299776821](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35299776821)
passed on `5fe5f70abd202e8a8b01fb68cdbacec3f86cbfed`, including the final
punctuation changes. The subsequent report-only commit does not change the
source, tests, dependencies or CI configuration verified by these two runs.

| Check | Verified result |
|---|---|
| Real Stanza compilation | 1,956 rules; every rule matches its source analysis. |
| Independent reparse/self-match | EN 416 / ES 392 / HE 403 / PT 394 / RU 351; zero dead rules. |
| Route matrix | 54 positive cases across five languages; 12 negative EN/RU cases; all passed. |
| Compilation cache | Verified hit with zero additional compilation parses. |
| Request analysis | Exactly one parse per service request; 4,116 total parses including compilation and independent reparse. |
| Warm pipeline identity | Repeated preparation retained the same five backend objects. |
| Preparation / compilation | 14.72 s / 323.17 s on this runner. |
| Complete NLP gate | 692.36 s, excluding dependency/model provisioning. |

| Language | Samples | Median | Nearest-rank p95 | Maximum |
|---|---:|---:|---:|---:|
| English | 60 | 170.93 ms | 205.43 ms | 205.71 ms |
| Russian | 60 | 149.46 ms | 185.51 ms | 192.09 ms |

The unchanged gates are median < 250 ms and p95 < 350 ms after explicit
preparation and representative warm-up. These measurements establish this
runner's behavior, not the latency of a deployed V2 bot. The workflow's
`v2-nlp-understanding-report` artifact contains the machine-readable results.
GitHub emitted action-runtime deprecation notices; the checks themselves
passed, without skipped NLP/model validation.

The final tree was compared with the Stage 3 baseline: only 31 V2 source,
test, configuration, schema, documentation and workflow files changed; no
files were deleted and every V1 file remained byte-identical. Local V2 file
hashes were verified against GitHub's committed blobs. The original 21
schema fingerprints were also compared individually and are unchanged.

## Reproduction

Run fast checks from the repository root:

```sh
python3 scripts/check_architecture.py
PYTHONPATH=src python3 -W error -m unittest discover -s tests -p 'test_*.py' -v
PYTHONPATH=src python3 scripts/contract_schemas.py --check
python3 -m compileall -q src scripts tests
```

For the model gate, use the dedicated V2 workflow or the explicit isolated
development commands in [architecture.md](architecture.md#7-executable-gates).
The model gate is not optional or silently skipped when models are missing.
It uploads a JSON report containing self-match, route and latency results.

## What was not changed

- No V1 files, main branch, release/version, PR or merge.
- No Docker build, deploy, restart or runtime entry-point switch.
- No credentials, Redis or development-runtime data changes; no live
  infrastructure-source queries.
- No PlanCompiler, graph, engine, collector execution or monitoring migration.
- No memory persistence, prompt-prefix/cache implementation, RAG execution,
  transport wiring, approvals or delivery.

The application is not yet runnable as a complete V2 bot. Statistical/model
understanding does not imply universal accuracy on unseen requests. This
stage's integration tests establish the reviewed corpus and listed regressions,
not general semantic correctness or end-to-end infrastructure parity.

## Stop gate

Stage 4 is complete. **Stop and wait for explicit permission before Stage 5
(PlanCompiler)**. No Stage 5 implementation or preparation has begun. Do not
switch the container, merge main or extend the scope.
