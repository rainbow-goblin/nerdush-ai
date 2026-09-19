# Nerdush AI V2 — Stage 12 report

Branch: `v2-rebuild`.
Starting checkpoint: `330f57c2edba82728ad19b5f2429f90b6ea149b1` (closed Stage 11).
Frozen V1/main baseline: `2a56669c17af5a564d0c2936225c3f5112d9affc`.

Implementation commit: [e80ae15c](https://github.com/rainbow-goblin/nerdush-ai/commit/e80ae15c7266f918ceb8b87ed424246b1d61beb9).

Stage 12 is complete within the component boundary below. Both required remote
source gates passed on the exact implementation commit. The closing update adds
this report only; it does not change the tested source or deploy an application.

## Delivered behavior

- Telegram message normalization, explicit user/group authorization and separate
  tenant/bot/chat/topic/actor/session identities; exact user text and untrusted quotes.
- Durable inbox, update/message deduplication and exclusive conversation admission
  before any graph effect. Identical redelivery cannot rerun a completed action.
- Recovery by canonical receipt after a lost local acknowledgement. Unproven running
  or cancelled work stays blocked for reconciliation and is never reclaimed by TTL.
- Session start/end/status/list controls, full challenge approval/rejection, current
  grant checks and rejection of expired plans without executing them.
- Explicit candidate budget measurement and remeasurement around pre-intake rollover;
  canonical history and the common prompt assembler retain their existing ownership.
- Ordered memory outbox delivery with per-part content identities, leased fencing,
  durable unknown state before each send and immutable acknowledged parts.
- Explicit retries only after confirmed failure, honoring Telegram `retry_after`;
  later answers cannot overtake an earlier unconfirmed delivery in their session.
- Lossless Unicode answer splitting, full retained JSON attachments, validated remote
  acknowledgements and advisory typing isolated from the lifecycle.
- Explicit HTTPS/polling adapters, persistent polling cursor and separate durable
  control notices. No worker starts on import or construction.

Full design, construction and command behavior: [transport.md](transport.md).

## Verification

| Gate | Result |
|---|---|
| Local Python 3.12.14, warnings as errors | 723 tests passed in 70.430 s, including 54 new transport regression methods. |
| Transport suite | 54 tests passed in 3.916 s. |
| Architecture | 113 V2 modules; no cycles or forbidden imports. |
| Schemas | 81 roots; three additive roots, all previous 78 fingerprints unchanged. |
| Source/test compilation | Passed. |
| GitHub Python 3.13.15 | [Passed](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35449133107): all 723 tests in 106.600 s; architecture, schema and compilation checks successful. |
| GitHub real Stanza, five languages | [Passed](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35449133100): 1,956 rules, no dead rules, 54 positive/12 negative routes and verified catalog cache hit. |

Real Stanza runner measurements:

| Language | Independent self-matches | Warm median | Warm p95 | Warm maximum |
|---|---:|---:|---:|---:|
| en | 416 | 155.3 ms | 183.3 ms | 184.8 ms |
| es | 392 | Not sampled | Not sampled | Not sampled |
| he | 403 | Not sampled | Not sampled | Not sampled |
| pt | 394 | Not sampled | Not sampled | Not sampled |
| ru | 351 | 129.9 ms | 166.6 ms | 172.4 ms |

Each timed language used 60 warmed samples. The existing gates remained median
<250 ms and p95 <350 ms. Model preparation took 15.716 s, cold compilation
293.198 s and the NLP check 628.931 s across 4,116 parser calls. These are isolated
GitHub runner measurements, not a live deployment or provider cache measurement.
The uploaded NLP report artifact is `10585598110` in the linked run.

The implementation tree was verified against Stage 11: exactly 30 intended file
additions/changes, no deletions; 604 other blobs retained unchanged, including V1.
No dependency, workflow, NLP dataset or test threshold was changed.

Transport tests exercise actual graph/planner/engine/acquisition/composition/memory
integration with controlled external IO, including a registered synthetic mutation.
They also cover concurrent workers/pollers, cancelled/lost acknowledgements, wrong
actor/chat/challenge, expired/revoked approval, missing checkpoints, incomplete
multipart delivery and complete artifact bytes. No real Telegram message was sent.

## Boundary and next gate

This is a usable transport component, not a running V2 bot. Production credentials,
live domain/provider adapters, provider-specific budget counters, command parity and
application startup remain Stage 13 integration work. Incoming photo/document content
is explicitly not extracted; outgoing retained artifacts currently use JSON export.

The graph checkpointer remains ephemeral. After its loss, a paused mutation cannot
be resumed from the transport journal; it becomes unknown and requires reconciliation.
Durable graph recovery and the operator recovery workflow remain readiness gates.
The Bot API adapter does not claim exactly-once delivery or blindly retry uncertainty.

No main merge, deployment, Docker build/restart, credential change or Redis/data
migration is included. V1 and the existing runtime entry points remain frozen.

Both required source gates are complete. **Stop before Stage 13 — live domain/provider
integration and parity** and wait for
explicit user permission. Stage 14 remains the separate clean cutover/removal of V1.
