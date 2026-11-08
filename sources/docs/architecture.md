# Current query language and semantic indexes (1.0.106)

Each published `Snapshot` now owns a generation-local `SemanticIndexes` bundle
alongside the existing scalar, composite and identity indexes. It is rebuilt
after canonical normalization and swapped atomically with the snapshot. It is
not serialized into `graph2.json` and never becomes a second source of truth.

The read-only `Snapshot.semantic` query alias exposes evidence-backed domain
views for normalized host dimensions, storage technologies, exact NFS
authorities and exports, compute/BMC/virtual GPU classes, guest placement,
transitive Checkmk dependencies, LLDP observations and most-specific subnet
attachments. Direct Cypher label scans use the semantic bundle rather than
walking the whole graph. Exact lookup APIs share those same generation-pinned
maps; `reindex()` replaces them together and existing captured generations keep
their previous bundle.

Conversation source segments are prepared around 16,384 estimated tokens while
several recent segments stay raw in the roughly 100,000-token hot window. These
are independent soft history targets. Interactive turns never await archival
extraction; only complete prepared prefixes can replace raw history. Since 1.1.03
there is no separate per-call context ceiling; output and tool reserves still apply.
Telegram's literal table width is 64 characters; complete cells remain retained
for Details and paging. Unknown source ages remain explicit but are grouped into
one compact note per answer.

## Earlier resident-graph foundation

The public data boundary now uses [read-only Cypher](cypher.md). MATCH reads
pinned registered inventory; explicit CALLs acquire source data or transform
complete saved selections. Private LQL acquisition remains transport only.
The historical architecture details below describe the resident source/lifecycle
foundation; old GET examples are not public query_infrastructure syntax.

# Nerdush AI runtime — 1.0.85

The infrastructure inventory is the published Python `topology2.model.Snapshot`.
`Topology2Repository` pins its generation and collection time. Startup collects and
validates a replacement before publishing it; configured static refresh does the
same atomic replacement. Failure or cancellation retains the previous generation.
There is no database projection or background Live-table ingestion.

`YAML/schema.yml` owns record types, field meanings, units, applicability
and normalization. `class_factory.py` generates the root and nested slotted
dataclasses from this schema; `records.py` only exports their names. `queries.yml`
owns source collection and Live-property bindings. Graph state is never restored
between container lifetimes. Colliding asset hashes are rehashed with random salt
until unique within the new graph, retaining both hosts.
`YAML/prompts/topology.yml` defines the small direct-object query language; it is not a
second inventory schema. Compatibility Live properties remain available to Python
consumers and read the monitoring socket on demand.

`YAML/enrichment.yml` selects static/remote adapters, applicability and acquisition
operations. The common executor projects independent source observations through
the existing reconciliation/merge chain. Hosts retain `sources.<collector>`
raw/patch/metadata/coverage and `resolution` origins/conflicts; published legacy
observation views derive from those records. Canonical query branches and Live
properties retain their existing roles. See [source contract](topology-sources.md).

`schema.yml.indexing` declares canonical hardware, source-patch and resolution
scopes plus composite keys; field types supply equality, range, text-value and
IP-range postings. LQL combines these indexes with residual expressions using
the same three-valued logic as traversal. `reindex()` validates asset/map keys
and rebuilds all derived references from the current graph. Repository rebuilds
stage a separate snapshot shell; errors and cooperative worker cancellation
retain the previous publication. A distinct index build ID connects dump reports
with INFO query logs without changing graph generation or collection time.

## Request execution

```mermaid
flowchart TD
  A[Context and language] --> E["E0 model: interpret or clarify"]
  E --> G[Configured tools]
  G --> E
  E --> H
```

All conversational requests enter E0. Grammar matches cannot select or execute
an action before the model interprets entity roles, scope and ambiguity. Language
detection remains available. The action catalogue is retained for explicit fixed
commands such as `/live_crit`, which cross the same infrastructure service, tool
logging, source-switch and retained-result boundary.

`base.yml`, `interpret.yml` and the execution profile form the stable prompt.
The primary model interprets the current objective and relevant dialogue, selects
an approach and tone, and answers or chooses an evidence tool in the same call.
There is no separate classifier, routing JSON, interpretation history, semantic
interpretation cache, cache validation worker or capability-selector call.

All registered, configured tools are visible on the first model invocation.
Registration, source switches and read-only query limits remain authoritative.
Context budgeting includes those same tool schemas. The active E0 candidate list
and ordered provider failover are preserved; configured E1/E2 policies do not
receive an automatic classification-based selection. `/persona` still supplies
independent saved role/style defaults; auto axes are chosen within the main call.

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
references and columns; row selections explicitly name their retained result references. Intermediate
tool results are not attached automatically. Broken explicit JSON or unknown result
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
sessions, checkpoints, conversation segments, archived-context retrieval and persistence
remain. The removed interpretation cache is no longer read or written; its old
Redis keys are not deleted. Provider prompt caching and evidence reuse remain. There is no SQL database dependency. Removed SQL ingestion/memory settings
and Live-table refresh settings are absent from the shipped `config.yml`.



### Telegram image input

The same authorized Telegram handler accepts photos, image documents and replies
to images. Media groups share one ordered E0 input after a configurable quiet
period. SessionRepository retains validated image bytes in an expiring
session-scoped Redis hash; user messages carry typed digest/provenance references.
The canonical transcript, archive reducer and LangGraph checkpoints contain no
base64 payloads. Immediately before a provider call the existing model pipeline
hydrates referenced images into LangChain standard image blocks. Only explicitly
image-capable configured candidates are eligible, and input budgets include a
configurable per-image reserve. Model serialization is shared with ordinary E0
execution, fallback and tool use. Referenced images in the working window survive
restart; textual archive retrieval does not itself hydrate older images. Missing
bytes are disclosed to the model. Raw uploads and their model interpretation do
not constitute confirmed incident knowledge.
