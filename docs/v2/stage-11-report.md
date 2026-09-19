# Nerdush AI V2 — Stage 11 report

Branch: `v2-rebuild`.
Starting checkpoint: `9624b8654569f642a0692f5f99542543035dd4e1` (closed Stage 10).
Frozen V1/main baseline: `2a56669c17af5a564d0c2936225c3f5112d9affc`.

Implementation commit: [9e1b682](https://github.com/rainbow-goblin/nerdush-ai/commit/9e1b682df6f1c67978a8d3083320d951c9e0b25f).

Stage 11 is complete within the component boundary below. Both required remote
gates passed on the exact implementation commit. The closing update changes
documentation only; it is not a deployment checkpoint.

## Delivered behavior

- Durable complete documents, immutable revisions/indexes, atomic expected-head
  publication, replay without re-embedding, withdrawal and retained history.
- Explicit document ACL before ranking, tenant/collection separation, current
  permissions and document-head checks before exposing retained results.
- Unicode BM25 plus optional hybrid cosine ranking with an explicit versioned
  embedding provider; no implicit model or hidden document/result/text cap.
- Declared freshness/expiry, safe known retries, deadlines, cancellation, empty
  results and source/authority failures remain explicit.
- Registered retrieval handlers use the existing planner, broker and lifecycle.
  Documentation, historical knowledge, style and live evidence stay distinct.
- Per-source required-knowledge enforcement at the engine and common boundary.
- Exact versioned citations are retained, validated and committed with the answer.
  RAG enters only the dynamic suffix; stable prompt blocks and L1 are preserved.
- Explicit operator indexing CLI and configuration. Full design and usage:
  [knowledge.md](knowledge.md).

## Verification

| Gate | Result |
|---|---|
| Local Python 3.12.14, warnings as errors | 669 tests passed in 71.714 s; includes 42 RAG regression methods. |
| Architecture | 103 V2 modules; no cycles or forbidden imports. |
| Schemas | 78 roots; seven additive roots, all previous 71 fingerprints unchanged. |
| Source/test compilation | Passed. |
| Operator CLI | Explicit local publish and identical replay passed using temporary synthetic input/storage. |
| GitHub Python 3.13.15 | [Passed](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35445543951): all 669 tests in 58.122 s, architecture/schema/compile checks successful on the exact implementation commit. |
| GitHub real Stanza, five languages | [Passed](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35445543935): 1,956 rules, no dead rules, 54 positive/12 negative routes and verified catalog cache hit. |

Real Stanza runner measurements:

| Language | Independent self-matches | Warm median | Warm p95 | Warm maximum |
|---|---:|---:|---:|---:|
| en | 416 | 178.1 ms | 221.3 ms | 238.3 ms |
| es | 392 | Not sampled | Not sampled | Not sampled |
| he | 403 | Not sampled | Not sampled | Not sampled |
| pt | 394 | Not sampled | Not sampled | Not sampled |
| ru | 351 | 149.5 ms | 186.5 ms | 195.0 ms |

Each timed language used 60 warmed samples. The existing gates remained
median <250 ms and p95 <350 ms. Model preparation took 15.825 s, cold compilation
299.156 s and the NLP check 651.087 s across 4,116 parser calls. These are isolated
GitHub runner measurements, not a live deployment or LLM cache measurement.
The uploaded NLP report artifact is `10584264591` in the linked run.

The implementation tree was verified against Stage 10: exactly 28 intended file
additions/changes, no deletions; 586 other blobs retained unchanged, including
frozen V1. The closing update only records acceptance and clarifies index-policy
documentation. No source, dependency, workflow, NLP dataset or test gate changed
after the verified implementation commit.

Tests exercise the real local data and control plane with controlled external
model/embedding adapters. This is not a claim of production relevance/recall,
provider performance, a running V2 bot or parity with live V1 infrastructure.

## Boundary and next gate

No live document corpus, external connector or embedding endpoint was enabled.
No main merge, deployment, Docker build/restart, credential change or Redis/data
migration is included. V1 remains frozen. Stage 11 provides the usable component
and explicit registration/ingestion seams for later application integration.

Both required source gates are complete. **Stop before Stage 12 — transport/Telegram** and wait for
explicit user permission. Three planned stages remain: 12 transport, 13 live
domain/provider integration and parity, 14 clean cutover/removal of V1.
