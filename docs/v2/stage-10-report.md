# Nerdush AI V2 — Stage 10 report

Branch: `v2-rebuild`.
Starting checkpoint: `33a42872d10f6332dbff6c9b82e76428b107290b` (closed Stage 9).
Frozen V1/main baseline: `2a56669c17af5a564d0c2936225c3f5112d9affc`.

This source checkpoint implements Stage 10. Remote acceptance results will be
recorded in a documentation-only closing commit after both required workflows
complete. It is not a deployment checkpoint or authorization to start Stage 11.

## Delivered behavior

- Durable scoped L1 pairs, frozen L2 catalogs/dynamic state and complete L3 archives.
- One transaction for canonical append, intent/audit/receipt, idempotency and
  outbound job; explicit optimistic conflicts and duplicate/lost-ack recovery.
- Candidate-aware pre-intake rollover API, complete-pair overlap and global
  sequence continuity, including zero overlap. No current-turn rollover or data cap.
- Immutable segment archives and a full session archive built from canonical rows.
- Leased local archive jobs, exact metadata passports, explicit scoped recall,
  and frozen C even when a passport completes asynchronously.
- Separate durable delivery state and job claims; expired/uncertain sends stay
  unknown until reconciliation. No transport message is sent by this stage.
- Canonical follow-up identity supplied by memory and checked in understanding,
  planning and graph. Validation audit survives `TurnState` v2 and memory commit.
- Durable logical-prefix observations and actual provider-reported cache usage,
  with unknown measurements and replay-deduplicated aggregates.
- The existing single prompt assembler remains the integration point.

Implementation, sequence and limits: [memory.md](memory.md).

## Verification before publication

| Gate | Result |
|---|---|
| Local Python 3.12.14 hermetic suite, warnings as errors | 626 tests passed in 60.786 s, followed by a new passing canonical-parent/UD regression. |
| Final memory suite | 32 regression methods passed in 1.513 s. |
| Architecture | 97 V2 modules; no dependency cycles or forbidden imports. |
| Schema gate | 71 roots: ten additive roots, explicit `TurnState` v1 → v2, all other 60 existing schema fingerprints unchanged. |
| Source/test compilation | Passed. |
| GitHub Python 3.13 | Pending exact source commit. |
| GitHub real Stanza | Pending exact source commit; existing five-language/latency gates unchanged. |

Tests cover atomic rollback, concurrent same/different request commits, restart,
lost commit acknowledgement, scope/audit integrity, archive overlap and full-session
deduplication, async completion/C stability, empty close, budget threshold, zero
history overlap, actual graph/UD parent identity, explicit recall, outbox lease
fencing, unknown delivery reconciliation, canonical E → D append and cache samples.

Graph, planner, execution, Broker, SQLite artifact/memory/model stores, composer
and validator are real in the integrated regressions. External infrastructure
source and model providers remain controlled adapters. No live model cache-hit
rate or live answer-quality claim is inferred from those tests.

## Explicit boundary

This is a component checkpoint, not a running V2 bot. Admission-time candidate
measurement and rollover calls, outbox scheduling and delivery recovery must be
wired by the later application/transport integration. The graph checkpointer
remains explicitly ephemeral; canonical memory is durable. Multi-worker exclusive
run admission is not supplied by a canonical commit transaction.

Archive passports are exact metadata, not unverified model summaries. No embedding,
semantic archive search, unconditional RAG or provider-specific cache mechanism is
introduced. Real RAG remains Stage 11; live providers/domain parity remain later.
No second NLP/evidence mechanism, model downgrade or pre-LLM collection cap was added.

Only `v2-rebuild` changes. No main merge, deployment, Docker build/restart,
credential change, Redis access or development-data change is included.

After the acceptance results are recorded, **stop before Stage 11 — actual RAG**.
Four planned stages remain: 11–14. Wait for explicit user permission.
