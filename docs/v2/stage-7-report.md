# Nerdush AI V2 — Stage 7 report

Date: 2026-09-18. Branch: `v2-rebuild`.
Starting checkpoint: `52e42d51171a605d480ceec1bec0e2d546ae3314` (Stage 6).
V1/main baseline: `2a56669c17af5a564d0c2936225c3f5112d9affc`.

## Scope delivered

- Seven plan-bound execution strategies implement the existing round execution
  port: clarification, provenance, action, evidence query, conversation,
  investigation and consultation with E2/E3/E4 preserved.
- The real deterministic Action DSL executes nested registered actions,
  collectors, tools, functions, reducers and renderers. Typed inputs/outputs,
  target roles, full payloads and retained execution receipts are checked.
- Whole-scope acquisition requests and exact per-step/per-target evidence
  validation preserve live, knowledge, memory and style separation. Model
  budgets never truncate raw collection or deterministic reduction.
- Investigations can propose refreshes only for already-planned idempotent read
  acquisitions with explicit transient failure or expired required evidence.
  The existing common graph retains round, approval, repair and commit ownership.
- Unknown tool outcomes are not retried. Mutation-bearing recipes stop remaining
  work after an unknown outcome. Dependency failures block downstream recipes.
- Nine new versioned contracts bring the total to 44; the previous 35 schema
  fingerprints are unchanged. No new dependency or graph node was added.
- Understanding, planning and Action DSL now use the same schema-declared target binding.
  The fleet/group regression exposed an earlier planner assumption that every
  identity field contained a canonical name despite an explicit `target_id`
  annotation. The fix honors the declared form and retains exact target grants.
  A subsequent full-chain regression also exposed canonical-name emission from
  UD/adaptive understanding for those explicit ID schemas. Verified UD identities
  now serialize to their declared form, and adaptive candidates are checked
  against that same form. One UD parse and the shared matcher remain unchanged.

## Verification

Local verification uses an isolated Python 3.12.14 environment with the pinned
V2 contract/graph dependencies. It does not use the development container,
credentials, Redis, live sources or model providers.

| Check | Result |
|---|---|
| Complete hermetic suite, warnings treated as errors | 503 tests passed (Stage 6: 440). |
| New engine/DSL/real-graph cases | 62 passed; one additional planner identity regression also passed. |
| Architecture/import boundaries | 74 V2 modules passed; no dependency cycles. |
| Versioned schema gate | 44 roots passed; all previous 35 unchanged. |
| Bytecode compilation | Passed for `src`, `scripts`, `tests`. |
| Pinned dependency consistency | `pip check` passed. |
| GitHub Python 3.13 fast gate | Pending for the Stage 7 source commit. |
| GitHub real Stanza gate, en/es/he/pt/ru | Pending for the Stage 7 source commit. |

The boundary regressions include 328 targets with zero model tool-call budget;
full 60+ KB data through reducer/renderer; all six existing action-family
shapes; reversed nested comparison roles; exact path/window and raw provenance;
missing/stale/future data; optional/required knowledge; cancellation; malformed
port results; HITL approval/rejection; uncertain mutation effects; bounded
investigation refresh; and no action replay on completed requests or answer repair.

Tests use real V2 catalog, planner, engine, DSL and LangGraph implementations.
External acquisition/tool/storage, final composition, semantic validation and
memory ports are explicitly controlled doubles. Passing these tests does not
establish live infrastructure behavior, model answer quality or V1 feature parity.

## Exact delivery boundary

The execution strategies do not call a model. Conversation and consultation
prepare the plan's context and preserve exact level/profile/budget policy for
the shared `compose_answer` phase. Final synthesis and semantic validation are
Stage 9 work; no unagreed committee or model order is introduced here.

Stage 8 must implement the Context Broker and evidence/storage services behind
the new acquisition and retention ports. Action tool adapters must enforce
current authorization, atomic mutation approval claiming and idempotency;
an operation key or in-memory checkpoint is not a distributed exactly-once guarantee.

The six monitoring-family fixtures prove generic engine/DSL mechanics. They are
not migrated live domain adapters or final report renderers. V2 is still not a
running application. No V1 source, runtime entry point, Docker build, deployment,
main-branch change, credentials, Redis or development data modification is included.

Detailed behavior and code map: [engines.md](engines.md).
Common graph behavior: [lifecycle.md](lifecycle.md).

## Stop gate

Stop after Stage 7. **Stage 8 — Context Broker and evidence — requires the user's
next explicit permission.** Do not proceed to model composition, memory/RAG,
transport, parity work, cutover or V1 removal under this authorization.
