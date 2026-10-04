# E0 architecture and context model — 1.0.42

## Authority and startup

`Topology2Repository` owns one published `ResidentGraph`, containing the current
`topology2.model.Snapshot`, its generation and capture time. This Snapshot is the
existing topology2 graph. There is no first-generation topology/card repository
in the active container. `load_settings` namespaces semantic routing with the
hash of the topology2 query description, not the legacy semantic field catalogue.

Telegram startup awaits Redis, then `topology2.initialize()`, then agent/NLP and
conversation stores. Existing Static collection and lazy Live owner functions
remain. Failed required startup sources fail startup; optional failures remain in
graph diagnostics. No host-card reconciliation, periodic graph recheck or weekly
Discovery job runs. Persistence, semantic-cache validation, model warmup and session
janitor jobs remain because they do not collect infrastructure facts.

## Request graph

```mermaid
flowchart TD
  A[Load context] --> B[Detect language]
  B --> C[NLP route]
  C -->|Selected action ID| D[Topology2Actions]
  C -->|No supported match| E[Semantic intent cache]
  E -->|Miss| F[LLM route without tools]
  E -->|Hit| G[Prepare bounded prompt]
  F --> G
  G --> H[E0 model and tool loop]
  H <--> J[query_topology2]
  H --> K[Present answer]
  D --> K
  K --> L[Persist]
```

The supported action IDs are `monitoring_summary`, `host_status`,
`host_logs_today`, `compare_hosts`, `host_group_report`, and `fleet_resources`.
`Topology2Actions` resolves identities directly through graph objects/indexes and
executes explicit graph projections. Controlled monitoring selectors retain their
meaning. Logs and unavailable fields receive an explicit gap response. Existing
Action DSL source files/compiled catalogue remain as matching compatibility;
their old collector/resolver steps are not executed by E0.

E0 is the only implemented profile. E1/E2 are future declarations. There is no
legacy broker collection plan, infrastructure delegation, old snapshot prefix,
workspace collection pass or extra model-visible tool in the active graph.

## Model contract and rendering

`AnswerDraft` contains `content.paragraphs`, `content.caveats`, and a
`presentation` declaration: `kind`, optional code `language`, exact `result_refs`,
and optional `{key,label}` columns. Layout-bearing content is rejected and gets
at most `agent.e0.max_draft_repairs` repair calls; invalid final output receives an
explicit failure message. General conversation can use no data references.

`present_answer` is a separate node. It reads the actual full materialized rows,
validates references and columns, preserves exact decimals/zeros, emits text,
lists, tables or code fences, and includes graph coverage/issues. It does not call
another model or recollect Live. Existing Telegram HTML conversion, chunking,
large-response file delivery and delivery receipts run afterward.

A complete rendered table can be produced without exposing every row to the model.
It is a presentation of code-selected data, not proof of full model review. The
prompt requires all relevant pages or a deterministic aggregate before claims
about the entire set. Join multiplication and aggregate omissions remain explicit.

## Result lifecycle and bounded model input

| Storage | Purpose | Lifetime |
|---|---|---|
| Resident topology2 graph | Authoritative Static identities, branches and indexes | Container lifetime; explicit refresh only |
| Request-local Live bindings | Fresh observations from graph owners | Query materialization |
| Graph result registry | Full validated selection, generation, Live provenance and rows | Active turn; cleared after graph execution/persistence |
| Tool evidence registry | Exact serialized delivered pages/parts with hashes | Active turn |
| Redis L1/checkpoints/L3 segments | Canonical conversation, continuity and audit | Existing retention settings |

`continue` returns another page of the same selection with no graph/network
re-evaluation. `read_result` reads only this turn's `query_topology2` evidence
parts; it cannot expose outputs from legacy tools. Cursors and references are
scope-isolated. Active turns retain results across slow provider calls; capacity
exhaustion returns a retention error before a new collection. Active selections
are not evicted by concurrent turns. The request semaphore bounds active memory;
`max_retained_results` bounds each active turn. Non-active cursors retain their
configured TTL and bounded eviction behavior.

Before **every** model call, `ModelCallPipelineMiddleware` counts the current
candidate's messages/tool schema and reserves output/safety capacity. Oversized
old tool messages become references while their bytes remain retained. Tool output
is delivered within the newly calculated budget. This preserves the existing
fallback behavior inside a tool cycle, avoiding repeated collection when a
provider fails after a successful tool call.

Stable system instructions and the complete generated tool description precede
request-local content. Existing OpenAI explicit cache boundaries and Fireworks
session affinity/automatic prefix caching remain. Compact routing history is
append-only; a bounded classifier view omits oldest interpretations when necessary.
Conversation segment preparation still archives old canonical dialogue and retrieves
relevant segment context. Semantic-cache records are interpretations, never facts.

## Persistence and limits

Only canonical Human/AI messages and conversation context survive checkpoints.
Tool exchanges, drafts, references and selected model details use untracked
channels. `persist` writes the rendered answer, usage, provenance and turn receipt
through existing session/outbox mechanisms. A process-provenance meta-question
receives the previous bounded execution manifest as metadata and preserves it;
it is never treated as current infrastructure evidence. Per-thread locks, admission semaphore,
deadlines, retry policy, progress streams and request timings remain.

Current coverage is intentionally unchanged. Host HARD state, services on
monitoring-only targets and today's raw logs are unavailable. `/live_crit` and
matching deterministic routes state these boundaries; no old structure supplies
the missing values. No new Redis inventory, SQLite store, source, dependency,
periodic refresh or E1/E2 runtime is introduced.
