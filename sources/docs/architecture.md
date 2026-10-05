# Executor architecture and context model — 1.0.54

## Authority and startup

`Topology2Repository` owns one published `ResidentGraph`, containing the current
`topology2.model.Snapshot`, its generation, capture time and native DuckDB projection.
The declarative record schema, collection catalogue and their documentation live in
`topology_spec/`; this directory is not another graph implementation.
`schema.yml` declares record meanings and types. `queries.yml: llm_prompt_file`
references `prompts/duckdb.yml` for SQL tool guidance/examples. Execution composes
`prompts/base.yml`, `e0.yml` and the shared included `answer.yml`. The optional
classifier composes `base.yml` and `understand.yml` with its typed routing contract.
`llm.defaults.execution_levels` binds E0/E1/E2 to ordered executor candidates and
stable prompts. `level_routing_enabled: false` keeps the active executor at E0;
the classifier also remains disabled. Enabling level routing later selects the
understood level's main executor, rather than making a consultation call.
Python contains generic execution, validation and rendering mechanisms.
This Snapshot is the existing topology2 graph. There is no first-generation topology/card repository
in the active container. `load_settings` namespaces semantic routing with the
hash of the topology2 query description, not the legacy semantic field catalogue.

Telegram startup awaits Redis, then collects topology2, builds every native static
relation and performs the initial bulk Live refresh before publishing the generation.
Failed required startup sources fail startup; optional failures remain in graph
diagnostics. JobQueue starts Static and Live refreshes at 80% of their configured
TTLs. A Static refresh stages a complete graph plus DuckDB replacement and swaps one
reference only after validation. A Live refresh transactionally replaces native Live
tables; readers already in a transaction keep their pinned generation. No host-card
reconciliation or weekly Discovery job runs.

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
executes explicit DuckDB plans. Controlled monitoring selectors retain their
meaning. Logs and unavailable fields receive an explicit gap response. Existing
Action DSL source files/compiled catalogue remain as matching compatibility;
their old collector/resolver steps are not executed by E0.

E0 is the only enabled execution level. E1/E2 reuse the bounded executor with
their own configured candidates/prompts when level routing is enabled. No extra
tools or budgets are granted by their names. The retired E2/E3/E4 delegation
engine and settings are removed. There is no
legacy broker collection plan, infrastructure delegation, old snapshot prefix,
workspace collection pass or extra model-visible tool in the active graph.

## Model contract and rendering

`AnswerDraft` contains `content.paragraphs`, `content.caveats`, and a
`presentation` declaration: `kind`, optional code `language`, exact `result_refs`,
and optional `{key,label,unit,display_unit}` columns. Byte source units are explicit;
display units support binary KiB/MiB/GiB/TiB and decimal kB/MB/GB/TB or exact bytes.
`summary_columns` applies the same labels and units to named SQL summaries. Named
summaries are model evidence by default and become user-facing tables only when the
presentation explicitly selects them.
`purpose` is `overview` (default), `list`, `comparison`, `diagnosis` or `details`,
chosen from the human request for any record type. `include_rows` defaults to true;
overview/comparison/diagnosis may explicitly display named SQL summaries only.
List/details normalize it to true to preserve their complete selected rows.
Missing/empty summaries fall back to rows. Older `detail=summary/full` declarations
normalize to overview/details; the provider-facing contract advertises only purpose.
`show_references` defaults to false and is enabled only for requested graph IDs/paths.
Layout-bearing content is rejected and gets
at most `agent.e0.max_draft_repairs` repair calls; invalid final output receives an
explicit failure message. General conversation can use no data references.

`present_answer` is a separate node. It reads the actual full materialized rows,
validates references and columns, preserves exact decimals/zeros, emits text,
lists, tables or code fences, and includes graph coverage/issues. It does not call
another model or recollect Live. Existing Telegram HTML conversion, chunking,
user-controlled row paging and delivery receipts run afterward.

Overview SQL computes meaningful groups, aggregates, material exceptions and unknown
counts over the complete requested scope. Complete lists retain all matching requested
entities/fields; comparison computes comparable differences; diagnosis includes relevant
failures, contradictions and gaps; details retrieves the requested depth and scope.
These policies are independent of the subject. Field meanings, units and roles belong
to the catalogue. Arbitrary first-N sampling and LIMIT solely to shorten an overview
are forbidden by the model/tool instructions. SQL summaries arrive with the first
model preview so later failures and unknowns can be included without continuation.

The renderer formats every displayed projected value. It neither selects relevant
observations nor creates a domain-specific semantic summary. Ordinary shallow
collections group identical structures; explicit details remain complete labeled
records. Telegram allocates widths from measured content, splits an over-wide grid
into column panels with the identity column repeated, keeps rows atomic, and bounds a
single table-cell preview with `telegram.reply_table_cell_max_chars`. The full SQL
selection remains retained. Telegram shows a first block and retains the remainder
for next-N/all delivery without re-querying. A summary-only view retains full SQL rows, skips their display work,
and still includes coverage/failure diagnostics. Refs are suppressed recursively
in display, including aliased refs and recursive JSON edges; the retained SQL rows
and resident graph are unchanged. Coverage counts and failure reasons remain visible.
Decimal unit conversion is deterministic; only display precision changes. Auto columns
whose keys end in `_bytes` use GiB; explicit column metadata can retain exact bytes.
Other numeric columns retain their values. Unknown values are never replaced by zero.

Byte display precision lives in `agent.e0.presentation` in config.yml. Obsolete
`nested_preview_items` and `nested_preview_chars` are removed. Telegram uses
`reply_table_width_chars` to bound monospace grids; long cells wrap without
unbounded padding/separators. `reply_table_page_rows` controls the first block and
subsequent blocks (default 10 rows). A request for 25 more delivers exactly 25 rows
in 10/10/5 blocks; all sends the remaining rows. Surrounding prose stays in order.
Counts explicitly include rows across all tables, or blocks for non-tabular detail.
`reply_pending_ttl_seconds` (900) and `reply_pending_max_results` (8 globally)
bound process-local presentation retention. The old file threshold and automatic
answer-file helpers are removed. Stale buttons never select another answer; chat,
topic and user identify the navigation owner. Session changes/new questions clear
pending delivery. Restart/expiry requires repeating the original request. No SQL,
Live read, LLM or extra workflow runs for navigation. Receipts stay partial until
all content is delivered. Explicit rack-server
inventory evidence now supplies an otherwise unknown server role; physical type
alone remains insufficient and explicit roles are preserved.

The existing orchestration final metadata records `purpose` and `include_rows`;
this adds no node or workflow. E0 interprets the request and writes SQL, DuckDB
computes the result, and the existing presentation/delivery nodes format and send it.

A complete rendered table can be produced without exposing every row to the model.
It is a presentation of code-selected data, not proof of full model review. The
prompt requires SQL summaries in the same plan for claims about the entire set.
Ordinary lists/tables finish after the first successful plan; unread preview pages
are rendered from the full reference without model review. Continuation is reserved
for substantive interpretation of specific unseen content that SQL cannot express.
Join multiplication and aggregate omissions remain explicit.

## Result lifecycle and bounded model input

| Storage | Purpose | Lifetime |
|---|---|---|
| Published topology2 generation | Authoritative Static graph plus native typed DuckDB relations | `static_ttl_seconds`; atomically replaced |
| Native Live relations | Latest bulk Checkmk observations, states and provenance | `live_ttl_seconds`; transactionally replaced |
| Graph result registry | Full validated selection, generation, Live provenance and rows | Active turn; cleared after graph execution/persistence |
| Tool evidence registry | Exact serialized delivered pages/parts with hashes | Active turn |
| Redis L1/checkpoints/L3 segments | Canonical conversation, continuity and audit | Existing retention settings |

The LLM-visible tool accepts only one complete DuckDB query operation. Its schema is
already embedded in the tool description; schema discovery, SQL-result continuation
and evidence-part reads are not model operations. Telegram continuation reads the
retained presentation directly with no graph/network re-evaluation. A second SQL call
in one turn is reserved for correcting a concrete rejected statement. Cursors and
references are scope-isolated. Active turns retain results across slow provider calls; capacity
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
session affinity/automatic prefix caching remain. The separate request-understanding
LLM classifier and its semantic cache remain code-configurable but are disabled in
the runtime configuration: E0 is the only execution profile, so the main tool-using
model interprets the original request directly. Local NLP routing and exact host
reference resolution still run before it. Conversation segment preparation still
archives old canonical dialogue and retrieves relevant segment context.

## Persistence and limits

Only canonical Human/AI messages and conversation context survive checkpoints.
Tool exchanges, drafts, references and selected model details use untracked
channels. `persist` writes the rendered answer, usage, provenance and turn receipt
through existing session/outbox mechanisms. A process-provenance meta-question
receives the previous bounded execution manifest as metadata and preserves it;
it is never treated as current infrastructure evidence. Per-thread locks, admission semaphore,
deadlines, retry policy, progress streams and request timings remain.

Available infrastructure sources are unchanged. Today's raw logs remain unavailable.
No old structure supplies missing values. No new Redis inventory, SQLite store,
source is introduced. E1/E2 share the same evidence and presentation mechanisms.

## DuckDB query execution

The nested topology2 object remains the collection output and authoritative Static
representation during this migration. The repository converts it once into native
typed DuckDB tables before publishing the same generation. Each query opens an
isolated cursor over that shared database; it does not walk the graph, serialize the
generation or create Static tables again. Static schemas and nested STRUCT/MAP/LIST
types derive from the same topology2 declaration. Recursive objects retain complete
JSON at recursive edges and remain traversable as typed rows via parent_ref.

A typed query plan contains final `sql`, optional positional `parameters`, an
optional static `live` selection of owner refs, and optional named `summaries`.
All statements bind against the published generation. The Live selection resolves
the requested owners in SQL and restricts the transactionally published TTL Live
tables; foreground model requests do not perform source calls. JobQueue refreshes
all declared owners in a bounded number of concurrent socat/Livestatus reads,
deduplicates shared service sources and decodes observations through the existing
catalogue/component projectors. A failed refresh retains the previous tables and
records the attempted time/error; age and stale status remain visible. Source
operations are never SQL UDFs. Setting `live_ttl_seconds: 0` retains the explicit
on-demand compatibility path.

`value_states` preserves explicit field availability and matching collector Run
outcomes, including failed/partial attempts retaining older values.
`provenance` preserves Live sources, retrieval and last-check timestamps.
`runs` retains static collector source, attempted/observed time and missing fields.
Native SQL NULL/joins/aggregates do not generate the former custom Evaluator's
`unknown_filters`/`unknown_joins` automatically. Coverage of omissions must be
expressed in SQL summaries (inputs, known, unknown and data_state counts).
Requested Live gaps also produce tool-level issues/coverage independent of SQL
filtering. `query_complete` means no requested Live gap was reported; it does not
certify collection of every optional static field. No inferred physical absence
is manufactured from NULL. Source-reported static absence is distinguished from
inapplicability, an unattempted collection, and failure.

Exact input decimals determine a common request scale. Values that exceed
DuckDB DECIMAL's 38-digit capacity are rejected rather than silently rounded.
SQL division and AVG follow native DuckDB return types, including DOUBLE.
SQL is SELECT/WITH-only, with external access, extension autoload/install,
spill files and configuration changes disabled. Memory, threads, deadline,
projection traversal, source batches, rows, result bytes and retention are bounded
by `agent.topology2_query`. Cancellation interrupts and joins the SQL worker
before closing its cursor. The owner connection remains for the published generation.
Cursors and rendering reuse retained results without another source call. Summaries
are rendered from retained SQL rows too.

`agent.topology2_query.sql_memory_mb` is explicitly 16384 MB. This maximum covers
resident Static relations together with Live staging and transactional replacement;
DuckDB does not preallocate the complete allowance at startup.
JSON ingestion is bounded by both `sql_ingest_batch_rows` and
`sql_ingest_batch_bytes`; the first reached limit closes the batch. Foreground SQL
uses `timeout_seconds`, while complete Live collection and atomic publication use
the independent `live_refresh_timeout_seconds` budget.

Static replacement and Live publication share one repository coordinator. The
background jobs are completion-rescheduled one-shot jobs, so scheduler ticks do
not create concurrent DuckDB generations. A waiting Live job rechecks whether a
new static generation or another Live operation already published fresher data.

E0's prompt forbids mechanical tool cascades and requires one complete SQL plan
per substantive question. New meaningful investigations and rejected-query fixes
remain valid. No additional LangGraph workflow or evaluator layer is introduced.


`/live_crit` uses two concurrent declared fresh Livestatus queries through the
existing topology2 reader/socat transport. Service filters are CRIT, HARD
(`state_type=1`), unacknowledged and outside scheduled downtime; host filters are
non-UP with the same applicability. These fleet reads include monitoring-only
objects, require no resident graph traversal and render separate Services/Hosts
sections. Optional selectors still resolve through current topology2 identity.
One source failure preserves the successful section without claiming health for
the failed scope. LLM infrastructure queries continue using the SQL service.

The design, measurements and remaining collector migration are documented in
[native-duckdb-plan.md](native-duckdb-plan.md).
