# Nerdush AI

Version **1.0.43** runs the active bot on **E0 with topology2 as its sole
infrastructure source**. The current graph coverage is unchanged. Static and
slow-changing data is collected once at container startup; existing Live
properties are evaluated when requested. No periodic graph refresh or Discovery
job is scheduled by the bot.

The pre-transition implementation is preserved in
[`pre-topology2-e0-20261004`](https://github.com/rainbow-goblin/nerdush-ai/tree/pre-topology2-e0-20261004).

## Request flow

```mermaid
flowchart TD
  A[Load context] --> B[Detect language]
  B --> C[NLP route]
  C -->|Matched action| D[Topology2 action]
  C -->|Unmatched| E[Cached intent or LLM route]
  E --> F[E0 LLM and tools]
  F <--> G[query_topology2]
  D --> H[Present answer]
  F --> H
  H --> I[Persist turn]
```

E0 has exactly one model-visible tool: `query_topology2(request)`. Its stable,
generated description includes the complete field catalogue, meanings, units,
Static/Live boundaries, bindings, query grammar, examples and result lifecycle.
Projections, predicates, joins, grouping, aggregates and sorting execute in code.
Missing information stays missing; no legacy infrastructure source is consulted.

NLP matching and the six existing action IDs remain. Deterministic execution now
uses `Topology2Actions`, followed by the same presentation node as the model path.
On an unmatched request, the existing semantic intent cache can avoid the LLM route
call; the answer then uses one bounded model/tool loop with provider fallback.
E1 and E2 remain future architecture declarations with no runtime tools or models.

## Content, presentation and paging

The model returns an `AnswerDraft`: plain semantic content plus a presentation
declaration. It does not author the final table or response markup. The renderer
reads full graph selections by request-scoped `result_ref` and emits exact values.
It can display all rows when only some pages were sent to the model. A conclusion
about every row still requires reviewing the needed pages or a graph-computed
aggregate; displaying data is not evidence that the model reviewed it.

The full bounded selection stays in process memory outside the model window.
`operation=continue` delivers the next graph page without repeating Live reads.
`operation=read_result` on the **same tool** reloads evidence parts that did not fit
or were moved out of the window. Every model call retains context-budget checking,
output reserves, provider caching and ordered fallback. Canonical dialogue,
segment rollover/retrieval, Redis checkpoints, turn receipts and persistence
outbox remain. Raw tool output and references are not durable conversation facts.
Results are cleared after the turn; later Live questions require new queries.

## Current limits

- `/live_crit` reports HARD CRIT services that are unacknowledged and outside
  scheduled downtime, using topology2 only. The current graph lacks host HARD
  state and has no services branch on monitoring-only targets, so those limits
  are stated in the response.
- `host_logs_today` states that logs are absent from the current graph. It does not
  call the old log collectors. Missing branches and execution limits remain
  explicit, including UNKNOWN and aggregate coverage.
- Large selections must stay within `agent.topology2_query` work, Live-read,
  byte and retention bounds. No data is silently truncated.
- Legacy infrastructure modules and Action DSL source declarations remain for
  compatibility/reference; their collection/planning/delegation paths are not
  used by E0. The compiled NLP catalogue supplies matching and action IDs.

## Configuration and deployment

`sources/config.yml` remains the sole runtime configuration. `agent.e0` controls
the bounded output-contract repair. `agent.topology2_query` controls graph and page
limits. E0 uses `collector_sources.cache` for resident graph access and
`collector_sources.checkmk` for Live; other legacy source switches do not enable
additional E0 collectors. Existing model order, secrets, paths, mounts and
requirements are retained.

| Item | Path or name |
|---|---|
| Entry point | `sources/bot.py` |
| Compose directory | `/opt/nerdush` |
| Host/container checkout | `/opt/nerdush/bot/code` |
| Container sources | `/opt/nerdush/bot/code/sources` |
| Application container | `nerdush-ai` |

Use the existing manual pull-and-restart deployment procedure. This change adds
no dependency, environment variable, database or automatic deployment. Keep API
keys and tokens in the existing secret mechanisms.

Public/operator commands: `/hello`, `/live_crit`, `/chat_status`, `/chat_new`,
`/chat_end`, `/profiling`. `/graph2_dump` exports the current resident graph for an
authorized private-chat operator. The old resident-snapshot dump is removed.

## Documentation

- [E0 architecture and context](sources/docs/architecture.md)
- [Topology2 graph and complete query contract](sources/topology2/README.md)
- [Declared tools and the active E0 tool](sources/docs/tool-inventory.md)
- [1.0.43 retired graph cleanup](sources/docs/releases/1.0.43.md)
- [1.0.42 release notes](sources/docs/releases/1.0.42.md)
- [Operator documentation](sources/docs/README.md)
