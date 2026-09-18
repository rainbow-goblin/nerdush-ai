# Nerdush AI V2 — Stage 2 report

Date: 18 September 2026 (UTC).
Scope: versioned immutable contracts, ports, serialization and invariant tests.
Parent: Stage 1, `3b7318f4b4d1bb07e5235f65f83f1ed87a3b5d7c` on `v2-rebuild`.
Unchanged V1 baseline: `main@2a56669c17af5a564d0c2936225c3f5112d9affc`.

## Outcome

The V2 control-plane contracts are implemented under `src/nerdush/contracts`.
There are 20 versioned root contracts, immutable nested types, nine protocol
ports and pure phase-boundary consistency checks. No application service or
runtime path is switched to use them in this stage.

See [contracts.md](contracts.md) for the schema inventory, field semantics,
ownership, cross-phase checks, rationale and exact limitations.

## Delivered

- Strict input/UD/intent/catalog/plan contracts and explicit permissions.
- Exact target/path/window evidence coverage and freshness evaluation.
- Separate raw evidence, projection, knowledge, memory and style channels.
- Frozen L2 and append-only canonical L1 checks, A–F prompt representation,
  provider/model cache lineage and candidate budgets.
- Exact draft/validation/commit bindings, persistence receipts and independent
  acknowledged/partial/failed/unknown delivery states.
- Tool/model envelopes and plan-bound approval metadata, without SDK classes.
- Closed wire codec, canonical JSON, schema export and 20-schema fingerprint gate.
- Pinned Pydantic dependencies allowed only in the `contracts` owner.
- Expanded isolated Python 3.13 V2 CI; existing V1 CI remains unchanged.

## Local verification before commit

Environment: Python 3.12.14; Pydantic 2.13.5. No service calls or credentials.

| Check | Result |
|---|---|
| Architecture/import/cycle gate | PASS: 38 V2 modules, no dependency cycles. |
| Full V2 unittest suite, warnings treated as errors | PASS: 169 tests (40 existing architecture + 129 contract tests); no skips. |
| Wire fixtures | PASS: all 20 root types have exact encode/decode and fingerprint round trips. |
| Schema drift gate | PASS: 20 versioned schema fingerprints. |
| Bytecode compilation | PASS for `src`, `scripts` and `tests`. |
| Route-shape fixtures | All seven engine families, six baseline action names/slots, E2/E3/E4, target/output variants and five language identifiers are representable. |
| Negative controls | Changed snapshots/plan/drafts, weakened obligations, cross-target or cross-scope evidence, unauthorized tools, unknown versions/keys, mutable inputs, memory rewrites and false delivery acknowledgement rejected. |

The workflow independently repeats the gates on the resulting commit with
Python 3.13. This pre-commit report does not predeclare its result; consult
the `V2 architecture and contracts` workflow for the per-commit evidence.

No new V1 pytest run was performed. Historical V1 results are not claimed as
validation of the new contracts or as proof of a working V2 application.

## Scope and limitations

- No V1 source/config/test changes, main merge, release, version bump or PR.
- No Docker/build/deploy/restart, Redis, runtime data or credential operations.
- No parser/model downloads, LLM calls, infrastructure access or external RAG.
- No PlanCompiler, orchestrator, graph, engine, runtime registry or adapter
  implementation; the corresponding component packages remain placeholders.
- No actual memory transaction, outbox processing, approval single-use claim
  or delivery deduplication. Protocols describe these obligations, not fulfill them.
- Logical prefix fingerprints do not promise provider cache hits. Semantic
  validation, real tokenizer/provider serialization and performance remain future work.
- Pure checks must be called by the future lifecycle. Python immutability and
  digests are not a hostile-code security boundary or cryptographic signatures.
- Route-shape fixtures are not end-to-end behavior or NLP recall tests. They
  do not close V1 runtime defects or the compiled-catalog acceptance gap.

## Stop gate

Stage 2 is ready for review. **Stop after the report and wait for explicit
permission before Stage 3.** Do not automatically start runtime wiring or
switch the development container to V2.
