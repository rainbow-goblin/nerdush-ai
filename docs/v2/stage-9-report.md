# Nerdush AI V2 — Stage 9 report

Branch: `v2-rebuild`.
Starting checkpoint: `0b972b8fc0ffa0af6774670b52e4e1a379dd6e34` (closed Stage 8).
Frozen V1/main baseline: `2a56669c17af5a564d0c2936225c3f5112d9affc`.

Implementation is prepared; remote acceptance results are recorded in the closing
update after both required workflows finish. This is not a deployment checkpoint.

## Delivered behavior

- Common composer connected to the existing seven-node graph for all engines.
- Deterministic registered action rendering, provenance, clarification, explicit denial and honest
  failure answers; model-free validation of their exact output.
- One A/B/C/D/E/F prompt assembler using real retained C, canonical D and original E.
- Complete retained material closure and model-facing structural deduplication;
  collection and original evidence remain independent of LLM budgets.
- Exact E2/E3/E4 profiles, per-candidate token preflight, bounded known retries,
  actual usage receipts and scoped durable model-operation claims.
- Structured answer documents, registered table mappings and deterministic full-row
  rendering; typed retained structured output is checked against the catalog.
- Common asynchronous validator, separate model review invocation, review usage in
  the total graph budget, bounded repair and retained validation audit.
- Nine additive contracts: 61 roots; all 52 earlier schema fingerprints unchanged.
- No provider SDK dependency, new NLP mechanism, graph edge or internal collection cap.

Implementation and limits: [composition.md](composition.md).

## Verification

Local Python 3.12.14 checks with pinned V2 dependencies:

| Gate | Result |
|---|---|
| Full hermetic suite with warnings treated as errors | 595 tests passed in 59.313 s (Stage 8: 560). |
| Additional final historical-index regression | Passed in 0.074 s. |
| Architecture boundaries | 91 V2 modules; no cycles or forbidden imports. |
| Schema gate | 61 roots; all 52 previous fingerprints preserved. |
| Source/test compilation | Passed. |
| GitHub Python 3.13 gate | Pending source-commit verification. |
| GitHub real Stanza gate | Pending source-commit verification. |

The 35 new regression methods (several parameterized internally)
cover real graph/engine/Broker/storage integration; E2/E3/E4 isolation; 328 output
rows across two retained datasets; empty tables; source/column/subarray omission;
typed JSON; source/coverage/draft tampering; five-language deterministic failures;
review rejection/repair/budget exhaustion; exact prefix stability; overflow and
candidate changes; known failures, unknown results, timeout, cancellation and
restart replay without a second provider invocation. Explicit permission denial
has a distinct localized response and does not ask the user to clarify it.

The graph, catalog, planner, engines, Action DSL, acquisition/storage, prompt
assembler, model runtime and common composer/validator in these tests are real.
External source/provider clients and canonical memory commit are controlled test
adapters. Passing these tests does not demonstrate live-model answer accuracy.

## Boundary and stop gate

Stage 9 implements provider-neutral answer machinery. The default provider list
is intentionally empty until explicit integration; no live LLM request was made.
This is not yet a running V2 bot. Domain/provider clients, durable memory, actual
RAG, transport, domain parity and cutover remain later work.

The existing freshness policy is retained: evidence is checked at execution
completion. Stage 9 does not invent a new post-composition freshness deadline.

Only `v2-rebuild` changes. No main merge, runtime/deploy/container change,
credential change, Redis access or development-data change is part of this stage.

After the required remote gates and closing report, **stop before Stage 10:
L1/L2/L3 memory, canonical persistence and cache behavior**. Wait for the user's
explicit permission. Five planned stages remain: 10–14.
