# Nerdush AI V2 — Stage 11 report

Branch: `v2-rebuild`.
Starting checkpoint: `9624b8654569f642a0692f5f99542543035dd4e1` (closed Stage 10).
Frozen V1/main baseline: `2a56669c17af5a564d0c2936225c3f5112d9affc`.

Implementation is under verification. The stage closes only after the exact
implementation commit passes both required remote gates.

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
| GitHub Python 3.13 | Pending exact-commit verification. |
| GitHub real Stanza, five languages | Pending exact-commit verification. |

Tests exercise the real local data and control plane with controlled external
model/embedding adapters. This is not a claim of production relevance/recall,
provider performance, a running V2 bot or parity with live V1 infrastructure.

## Boundary and next gate

No live document corpus, external connector or embedding endpoint was enabled.
No main merge, deployment, Docker build/restart, credential change or Redis/data
migration is included. V1 remains frozen. Stage 11 provides the usable component
and explicit registration/ingestion seams for later application integration.

After verification, **stop before Stage 12 — transport/Telegram** and wait for
explicit user permission. Three planned stages remain: 12 transport, 13 live
domain/provider integration and parity, 14 clean cutover/removal of V1.
