# Nerdush AI V2 — Stage 6 report

## Scope and status

Authorized scope: **Stage 6 — one LangGraph lifecycle**, following the user's
explicit continuation after Stage 5. Branch: `v2-rebuild`.
Stage 5 base: `4b87a7675019fa4253f0a0c6206d8b58140560aa`.
Main/V1 baseline: `2a56669c17af5a564d0c2936225c3f5112d9affc`, version 0.9.79.

Stage 6 is complete. Implementation, local verification, fast CI and the
five-language real Stanza gate passed on source commit
[`86f17f9c89d8719487bef8fbe9d6ac2c7f70b9e3`](https://github.com/rainbow-goblin/nerdush-ai/commit/86f17f9c89d8719487bef8fbe9d6ac2c7f70b9e3).
The subsequent closure commit changes this report only.
Stage 7 execution engines are not authorized by this stage.

## Delivered behavior

- One actual LangGraph with seven stable nodes: intake, understand_turn,
  compile_plan, execute_plan, compose_answer, validate_outcome, persist_turn.
  All engine families and E2/E3/E4 use the same topology.
- Typed, immutable phase envelopes and strict input/intent/UD/catalog/policy/
  authority/memory/plan/result/draft/receipt bindings. Understanding and planning
  are integrated without a second parse or hidden routing decision.
- Bounded investigation continuation using only planned read acquisitions.
  Existing evidence and unrelated completed work cannot be silently replaced.
  No raw collector/target count is restricted by model budgets.
- Bounded composition/validation repair without repeating understanding,
  planning, acquisition or actions. Common outcome checks precede commit.
- Real HITL interrupt/resume before effectful execution, with exact request,
  challenge, actor, scope, plan and expiry checks. SDK update/goto commands are
  not public inputs. Cancelled/partially resumed approval requires reconciliation.
- Request-key conflict detection, same-instance concurrent duplicate exclusion,
  typed JSON checkpoints, stable operation keys and no automatic replay of
  incomplete effectful runs or unknown persistence outcomes.
- Cumulative model-call accounting, unchanged operational deadlines across
  loops, completion-time evidence freshness, and a checkpointed phase trace.
- Canonical commit only for an accepted, correctly bound outcome. Final
  original-user/validated-assistant pair and sequence are checked in the receipt.
  Delivery remains independent and is not invoked by this graph.

Exact implemented order, all edges, failure conditions, ports, source locations,
and responsibility limits are documented in [lifecycle.md](lifecycle.md).

## Local verification

Environment: isolated Python 3.12.14 virtual environment, Pydantic 2.13.5,
LangGraph 1.2.11 and the pinned dependency closure in `requirements-v2-graph.txt`.

| Gate | Result |
|---|---|
| Full isolated V2 suite, warnings as errors | PASS: 440 tests; no skips, 16.446 seconds. |
| New Stage 6 tests | PASS: 55 graph/boundary tests, including negative cases and actual checkpoint interrupt/resume. |
| Previous stages | All 385 prior tests retained. |
| Architecture/import/cycle check | PASS: 65 V2 modules, no cycles. LangGraph is permitted only in `turn`. |
| Versioned schema gate | PASS: 35 roots. All 26 prior fingerprints individually compared and unchanged. |
| Dependency consistency | PASS: `pip check`. |
| Bytecode compilation | PASS: src, scripts and tests. |
| Stage 4 → Stage 5 → Stage 6 integration | PASS: five languages with the controlled UD test parser; one parse per request. |
| Local real Stanza | Not run: no local models/PyTorch. Mandatory GitHub real-model gate retained. |
| Final source GitHub fast CI | PASS on Python 3.13: 440 tests in 13.687 seconds, 65-module architecture gate, 35-root schema gate, bytecode compilation. |

[Fast CI run 35343443869](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35343443869)
passed on the source commit above.

Before publishing, all 128 local overlay files were compared with the resulting
GitHub blob hashes. Exactly 23 reviewed V2 code/test/config/schema/workflow/doc
files changed relative to Stage 5; no existing file was deleted and no V1 file
changed. The main branch remained at the recorded baseline.

The full suite uses real LangGraph, pure real PlanCompiler and synthetic phase
ports; it performs no provider, infrastructure, Redis or transport calls. The
five-language cross-owner integration uses the controlled test parser and is
not presented as real Stanza validation. Existing NLP implementation, reviewed
datasets, 4/1 thread settings and real-model thresholds are unchanged.

## Real Stanza verification in GitHub CI

[Real-model run 35343443873](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35343443873)
passed on the same final source commit, using Python 3.13 and the pinned NLP
dependencies. Its [JSON report artifact](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35343443873/artifacts/10545612928)
contains the measured results.

| Check | Result |
|---|---|
| Stanza preparation | 11.176 seconds; all five languages ready. |
| Cold catalog compilation | 242.930 seconds; 1,956 rules. |
| Independent rule self-match | EN 416, ES 392, HE 403, PT 394, RU 351; no dead rules. |
| Route regression matrix | 54 positive and 12 negative cases passed. |
| Catalog cache | Verified cache hit after cold compilation. |
| Actual UD parses across the gate | 4,116. |
| Whole NLP verification command | 521.290 seconds. |

Warm latency measurements include 60 samples per language:

| Language | Median | p95 | Maximum |
|---|---:|---:|---:|
| English | 129.334 ms | 162.228 ms | 165.309 ms |
| Russian | 107.598 ms | 140.691 ms | 142.766 ms |

These measurements validate the existing NLP/understanding path on the CI runner.
They are not deployment measurements or an end-to-end benchmark of future engines.
The full lifecycle integration test above separately exercises the real graph and
compiler with controlled parser and phase-port doubles.

## Important implementation finding

An approved execution interrupted before its next checkpoint can leave a
checkpoint whose state still says `waiting_approval`. Checking that field alone
would allow another resume to repeat an effect. The facade now checks the actual
pending interrupt plus persisted resume/error writes, and refuses such a replay.
A regression cancels the executor after approval, rebuilds the graph over the
same checkpointer, and verifies that neither resume nor duplicate run calls it again.

Final boundary review also caught a provenance distinction: scoped canonical
historical attachments and retrieved archive references are legitimate citations,
but cannot satisfy current live-data requirements. Both the valid provenance path
and an attempted historical-for-live substitution have regression coverage.

## Limits and next owner responsibilities

1. Stage 6 supplies orchestration and interfaces, not Stage 7 execution engines.
   Its executor/composer/validator/memory test doubles are not runtime adapters.
2. The provided checkpointer is explicitly ephemeral. Durable checkpoint storage,
   multi-worker leases, atomic mutation approval claims and tool idempotency are
   not implemented. No exactly-once guarantee is claimed.
3. Model owners must enforce the supplied remaining allowance before calls;
   the graph checks reported usage afterward. Semantic answer/output validation
   is an injected owner, not implemented by graph-boundary checks alone.
4. Raw evidence remains complete and reference-based. L1/L2/L3 storage, prompt
   prefix/cache assembly, retrieval, delivery, live domain adapters and application
   startup retain their agreed future ownership.
5. Stage 6 adds nine wire roots; existing contracts and the V1 plan schema remain
   unchanged. No silent schema drift or implicit fallback to the old runtime.

## Reproduction

```sh
python3 -m pip install -r requirements-v2-graph.txt
python3 scripts/check_architecture.py
PYTHONPATH=src python3 -W error -m unittest discover -s tests -p 'test_*.py' -v
PYTHONPATH=src python3 scripts/contract_schemas.py --check
python3 -m compileall -q src scripts tests
```

## Scope guard and stop

No main/V1 source, runtime entry point, release/version, Docker build, deployment,
restart, credentials, Redis or running development data is changed. No engine,
live adapter, model provider, durable store or delivery implementation is started.

**Stop after Stage 6 and await explicit permission before Stage 7.**
