# Nerdush AI V2 — Stage 8 report

Branch: `v2-rebuild`.
Starting checkpoint: `726971ec3beb3725fc0780e8c2537c6e9ef96af2` (closed Stage 7).
Frozen V1/main baseline: `2a56669c17af5a564d0c2936225c3f5112d9affc`.

Stage 8 is complete within the component boundary described below.
Implementation commit: [0bdbc9b](https://github.com/rainbow-goblin/nerdush-ai/commit/0bdbc9b248bfcc8ab7e91cb4f04e26b30a7d0aac).
Both remote gates below verified that exact source commit. This closing report
update changes documentation only.

## Stage 7 completion recheck

The user interrupted the previous session after it appeared stuck around
GitHub Actions and reported increasing the GitHub budget. Stage 7 was therefore
verified again before any Stage 8 work:

- Source commit `58ef6e63ec4ca9df06aa91d5adbc2cec299d1347` passed the
  [fast Python 3.13 gate](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35357989110)
  and [real five-language Stanza gate](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35357989064).
- The closing `726971e` commit changed documentation only. Its
  [fast gate](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35359364672)
  completed successfully: 503 tests in 17.687 s and 74 architecture modules.
- Real Stanza logs confirmed 1,956 rules, zero dead rules, 54 positive and
  12 negative routing checks, all five languages and a verified cache hit.
- The final recorded Stage 7 CI completion was 2026-09-18 14:57 UTC.
  A long-running or interrupted chat session did not leave a pending code gate.

The repository evidence establishes Stage 7 completion within its documented
component scope. It does not establish why the chat UI appeared stuck for
436 minutes. Stage 8 proceeded under the user's conditional authorization.

## Delivered behavior

1. **Context Broker.** Executes only selected dependency-ready acquisitions
   and explicit retrievals from the immutable plan. Preserves every target and
   evidence requirement. Groups identical idempotent reads, maps their outcomes
   back to exact requirements and processes all work with bounded concurrency.
2. **Tool runtime.** One internal execution boundary for collectors and Action
   DSL tools. Enforces typed async source adapters, current authorization,
   target argument binding, resource lanes, pagination, explicit known retries,
   deadlines and cancellation.
3. **Evidence service.** Retains full raw pages and outputs, produces exact
   target/path/window observations, applies freshness and accepted-status rules,
   and stores typed projections separately from originals. A discoverable index
   connects step references to their projections.
4. **Durable local storage.** SQLite artifact retention and invocation/approval
   journals use transactions, immutable operation bindings, integrity checks
   and scoped reads. Restart does not make a known completed invocation run again.
   Uncertain effects require reconciliation.
5. **Approval protection.** An approval owns one execution and its nested
   invocation claims. It cannot authorize a second execution. Unknown mutations
   stop remaining action work through the existing Action DSL boundary.
6. **RAG seam.** Explicit retrieval results are checked for authorized source,
   request/scope, authority, timestamps and retained references. Knowledge, live
   evidence and style remain separate. Actual retrieval/index/ranking belongs
   to Stage 11.
7. **Explicit construction.** `app/acquisition.py` requires an absolute storage
   directory, registered adapters, a current-authority provider and configuration.
   Services connect to the existing Stage 7 engines and common graph.
8. **Contracts and documentation.** Eight new wire roots bring the total to 52.
   All 44 prior schema fingerprints remain unchanged. Exact interfaces and
   limits are documented in [acquisition.md](acquisition.md).

Collection is not truncated by LLM tool-call/token limits. Resource concurrency,
authority and deadlines continue to apply. No new top-level route, graph node,
NLP detector, provider dependency or model call was introduced.

## Verification

Local checks use isolated Python 3.12.14 with pinned V2 dependencies and temporary
SQLite files. They do not use the running development container, credentials,
Redis, live monitoring sources or model providers.

| Check | Result |
|---|---|
| Full hermetic suite, warnings treated as errors | 560 tests passed in 55.103 s (Stage 7: 503). |
| New acquisition/storage/runtime/graph cases | 57 tests, including the cases below. |
| Architecture and direct-import boundaries | 83 V2 modules; no dependency cycles. |
| Versioned schema gate | 52 roots; all prior 44 fingerprints unchanged. |
| Compile source/development checks | Passed for `src`, `scripts`, `tests`. |
| GitHub Python 3.13 fast gate | [Passed](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35399321811): 560 tests in 85.159 s, architecture, schemas and compilation on `0bdbc9b248bfcc8ab7e91cb4f04e26b30a7d0aac`. |
| GitHub real Stanza, en/es/he/pt/ru | [Passed](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35399322053): 1,956 rules, no dead rules, 54 positive and 12 negative routes, verified catalog cache hit on the same source commit. |

Real-Stanza measurements from the isolated GitHub runner:

| Language | Independent rule self-matches | Warm median | Warm p95 | Warm maximum |
|---|---:|---:|---:|---:|
| en | 416 | 128.2 ms | 160.2 ms | 161.9 ms |
| es | 392 | Not sampled | Not sampled | Not sampled |
| he | 403 | Not sampled | Not sampled | Not sampled |
| pt | 394 | Not sampled | Not sampled | Not sampled |
| ru | 351 | 105.6 ms | 137.3 ms | 141.8 ms |

There were 60 warmed samples for each timed language. The existing median
<250 ms and p95 <350 ms thresholds are unchanged. Preparation took 11.069 s,
cold compilation 239.861 s, and the full NLP check 515.257 s across 4,116
parser calls. These are runner measurements, not measurements of the user's
development container or of acquisition throughput.

The new regressions cover:

- All 328 targets actually collected and individually evidenced with zero model
  tool-call budget; complete 12-page collection per target; 60+ KB raw data
  through retention and 80+ KB through real Action DSL execution.
- Coalesced tool calls with distinct evidence paths; a missing path does not
  taint another successful path; concurrent request sharing and cancellation.
- Cross-scope reads, metadata/digest corruption, operation conflicts, concurrent
  claims, process re-opening, exact Unicode chunk reconstruction and retained
  partial pages.
- Missing/wrong-target/wrong-window/stale/future facts, cursor cycles, malformed
  source contracts, missing merger, partial retry rejection and known retry policy.
- Permission/target revocation, deadline while queued, storage failure,
  unknown source outcomes, approval rejection/reuse and uncertain mutation effects.
- Actual common LangGraph plus real engines/Broker/storage, bounded investigation
  refresh, collection aggregate scope, mandatory/optional RAG and style isolation.

External source, authority and retrieval adapters are controlled test doubles.
The generic services, SQLite stores, catalog, planner, engine, Action DSL and
graph exercised by these tests are real implementations.

## Delivery boundary and remaining work

This is not yet a running V2 application. Real monitoring/network adapters have
not been migrated and provider synthesis/semantic answer validation has not run.
Tests establish component behavior, not V1 parity or external exactly-once effects.

The SQLite adapter supports local shared files; it is not a distributed store.
Resource scheduling/single-flight is process-local. Cross-process duplicate
operations are rejected through durable claims. Crash recovery of an uncertain
operation requires reconciliation; automatic recovery of such effects is not
implemented. Retention GC, streaming large-blob reads, live cross-turn caching
and deployment storage policy are also not implemented.

L1/L2/L3 conversation persistence and prompt caching remain Stage 10; real RAG
remains Stage 11. Typed projections do not replace the complete dataset with
a model-facing summary.

Changes are restricted to the V2 development branch. The frozen V1 source,
main branch, runtime entry points and container remain unchanged.

## Stop gate

Both remote code gates passed and their exact source commit is recorded above.
Stop before **Stage 9: composition and answer validation** and wait for the
user's permission. Stage 9 has not started.
