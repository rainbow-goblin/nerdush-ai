# Nerdush AI V2 — Stage 10 report

Branch: `v2-rebuild`.
Starting checkpoint: `33a42872d10f6332dbff6c9b82e76428b107290b` (closed Stage 9).
Frozen V1/main baseline: `2a56669c17af5a564d0c2936225c3f5112d9affc`.

Implementation commit: [1e4615f](https://github.com/rainbow-goblin/nerdush-ai/commit/1e4615f101189a5aa368b12153cec13022716b4c).

Stage 10 is complete within the component boundary described below. Both required
remote gates passed on the exact implementation commit. This closing update
changes documentation only. It is not a deployment checkpoint.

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

## Verification

| Gate | Result |
|---|---|
| Local Python 3.12.14 hermetic suite, warnings as errors | 626 tests passed in 60.786 s, followed by a new passing canonical-parent/UD regression. |
| Final memory suite | 32 regression methods passed in 1.513 s. |
| Architecture | 97 V2 modules; no dependency cycles or forbidden imports. |
| Schema gate | 71 roots: ten additive roots, explicit `TurnState` v1 → v2, all other 60 existing schema fingerprints unchanged. |
| Source/test compilation | Passed. |
| GitHub Python 3.13 | [Passed](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35407782625): all 627 tests in 87.522 s, architecture/schema/compile gates passed on the exact implementation commit. |
| GitHub real Stanza | [Passed](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35407782630): all five languages, 1,956 rules, no dead rules, 54 positive/12 negative routes and verified catalog cache hit. |

Real Stanza runner measurements:

| Language | Independent self-matches | Warm median | Warm p95 | Warm maximum |
|---|---:|---:|---:|---:|
| en | 416 | 153.2 ms | 182.9 ms | 212.1 ms |
| es | 392 | Not sampled | Not sampled | Not sampled |
| he | 403 | Not sampled | Not sampled | Not sampled |
| pt | 394 | Not sampled | Not sampled | Not sampled |
| ru | 351 | 129.2 ms | 165.7 ms | 167.5 ms |

Each timed language used 60 warmed samples. Unchanged gates: median <250 ms,
p95 <350 ms. Model preparation took 15.364 s, cold compilation 287.868 s and
the NLP check 620.822 s across 4,116 parser calls. These are isolated GitHub
runner measurements, not the development container or a live LLM cache rate.
The uploaded report artifact is `10573218373` in the linked NLP run.

The source tree was verified against Stage 9: exactly 32 intended additions/
changes, no deletions, frozen V1 `sources/` untouched and `main` still at the
recorded baseline. The closing update only records acceptance and aligns
current-stage documentation.

Tests cover atomic rollback, concurrent same/different request commits, restart,
lost commit acknowledgement, scope/audit integrity, archive overlap and full-session
deduplication, async completion/C stability, empty close, budget threshold, zero
history overlap, real graph/UnderstandingService parent identity with controlled
UD/adaptive adapters, explicit recall, outbox lease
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

Both required remote source gates are complete. **Stop before Stage 11 — actual RAG**.
Four planned stages remain: 11–14. Wait for explicit user permission.
