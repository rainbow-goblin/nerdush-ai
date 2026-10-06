# Nerdush AI runtime — 1.0.61

The infrastructure inventory is the published Python `topology2.model.Snapshot`.
`Topology2Repository` pins its generation and collection time. Startup collects and
validates a replacement before publishing it; configured static refresh does the
same atomic replacement. Failure or cancellation retains the previous generation.
There is no database projection or background Live-table ingestion.

`topology_spec/schema.yml` owns record types, field meanings, units, applicability
and normalization. `queries.yml` owns source collection and Live-property bindings.
`prompts/topology.yml` defines the small direct-object query language; it is not a
second inventory schema. Compatibility Live properties remain available to Python
consumers and read the monitoring socket on demand.

## Request execution

```mermaid
flowchart TD
  A[Context and language] --> B[NLP route]
  B -->|Matched| C[Deterministic action]
  B -->|Unmatched| D[Cached intent or optional classifier]
  D --> E[Primary model loop]
  E -->|Needs another domain| F[request_tools]
  F --> E
  E --> G[Task tools]
  G --> E
  C --> H[Presentation and persistence]
  E --> H
```

The existing action IDs remain: monitoring_summary, host_status, compare_hosts,
fleet_resources, host_group_report and host_logs_today. Resources use resident
queries. Host/group state uses socket queries. Problem summaries use the focused
monitoring report. Missing log support is stated explicitly. Deterministic calls
cross the same tool logging, source-switch and retained-result boundary.

Classifier output and semantic-cache hits are recommendations, not evidence.
`request_type` and optional `tool_domains` select initial infrastructure/web
capabilities independently of role and style. Older cache records without domains
are interpreted using their request type. Changes to the query/tool contract
invalidate incompatible cached recommendations through the catalogue fingerprint.

`ToolSelectionMiddleware` supplies only enabled data schemas to each provider
invocation and verifies the same boundary during execution. `request_tools` is a
small capability selector available to the primary model: it opens infrastructure,
web or both inside the current turn when routing was wrong, uncertain or disabled.
Ordinary conversation calls no data tool. Domains live in invocation state, are
reset on the next user request and cannot leak between concurrent requests. Ordered
provider fallback retains that state. Context budgeting uses the actual visible
schemas, not the complete registered tool collection.

## Data tools

| Tool | Source | Purpose |
|---|---|---|
| `query_topology(request)` | Pinned resident Snapshot | Inventory, topology paths, filters, calculations, grouping |
| `query_monitoring_problems` | Filtered Livestatus requests through socat | WARN/CRIT/UNKNOWN and host outages; optional critical/actionable scope |
| `query_livestatus(query)` | Livestatus UNIX socket through socat | Native Checkmk LQL, current checks, counters, historical tables and metrics |
| `search_web` | Tavily | Public web evidence with source URLs |

The topology language starts with `GET <Snapshot path>` and supports Columns,
Filter, And/Or/Negate, OrderBy, explicit Limit, repeated Stats and StatsGroupBy.
Nested maps/lists expand to records; `host` refers to their owning host. Expressions
support declared field paths, len(collection), constants and bounded arithmetic.
It does not implement arbitrary joins or execute Python or SQL. Detailed semantic
schema discovery is available on demand. Live properties are excluded from this
static query surface and cannot cause implicit per-host source reads.

For example:

```text
GET hosts
Columns: name AS host, hardware.memory.usable_bytes AS ram_bytes
Filter: hardware.memory.usable_bytes > 322122547200
OrderBy: name
```

Coverage reports inputs, matches, unknown filter outcomes and projected-field
known/unknown counts over the input scope. Null calculations remain null, empty
sum/min/max/avg remain null, and missing values are never zero or healthy. Source
failures, generation and static staleness accompany results. Query byte, traversal,
row, depth, time and retained-result bounds come from `config.yml`; exceeding them
returns an explicit error rather than a partial success. Static queries perform
no socket reads. A query's model preview may be smaller than its immutable retained
selection.

Tavily registration follows `web_search.enabled`; execution also respects the
collector_sources.web_search switch. `TAVILY_API_KEY` supplies credentials. The
HTTP client is created on first search and closed at application shutdown. Cache
identity includes topic and include_answer as well as the query and search depth.
No live internet call is needed for ordinary conversation.

## Answers and mobile delivery

Natural text is accepted for dialogue, writing, translation, explanations and web
answers. Infrastructure answers may use `AnswerDraft` to select retained result
references and columns; a plain infrastructure answer automatically receives the
results collected in that invocation. Broken explicit JSON or unknown result
references still follow bounded repair. General prose needs no JSON repair call.

The renderer uses complete request-scoped results, never re-queries for table
pages, and preserves missing values and source failures. State monitoring rows
are normalized to four presentation fields: circle, host, age and details. Service
name is included in details. Telegram renders each record as a blockquote with
host/age on the first line and details below. Green means OK/UP, yellow WARN, red
CRIT/DOWN/UNREACHABLE and white unknown. Age denotes time in the state; it does not
represent the last-check freshness.

The paging layer retains all rows, initially sends the configured number, and
waits for next-N/all. Long details are split only at transport boundaries, without
cell truncation or repeated evidence/model calls. Consecutive quote lines become
one safe Telegram blockquote entity. Other inventory tables retain their existing
presentation options.

## Operations

Code is bind-mounted. Deployment uses the existing restart-only script; no image
build or entrypoint change is required. The operator deploys manually. Redis
sessions, checkpoints, conversation segments, semantic cache and persistence
remain. There is no SQL database dependency. Removed SQL ingestion/memory settings
and Live-table refresh settings are absent from the shipped `config.yml`.
