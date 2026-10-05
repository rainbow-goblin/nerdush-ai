# E0 architecture and context model — 1.0.44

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
executes explicit DuckDB plans. Controlled monitoring selectors retain their
meaning. Logs and unavailable fields receive an explicit gap response. Existing
Action DSL source files/compiled catalogue remain as matching compatibility;
their old collector/resolver steps are not executed by E0.

E0 is the only implemented profile. E1/E2 are future declarations. There is no
legacy broker collection plan, infrastructure delegation, old snapshot prefix,
workspace collection pass or extra model-visible tool in the active graph.

## Model contract and rendering

`AnswerDraft` contains `content.paragraphs`, `content.caveats`, and a
`presentation` declaration: `kind`, optional code `language`, exact `result_refs`,
and optional `{key,label,unit,display_unit}` columns. Byte source units are explicit;
display units support binary KiB/MiB/GiB/TiB and decimal kB/MB/GB/TB or exact bytes.
`summary_columns` applies the same labels and units to named SQL summaries.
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
large-response file delivery and delivery receipts run afterward.

Overview SQL computes meaningful groups, aggregates, material exceptions and unknown
counts over the complete requested scope. Complete lists retain all matching requested
entities/fields; comparison computes comparable differences; diagnosis includes relevant
failures, contradictions and gaps; details retrieves the requested depth and scope.
These policies are independent of the subject. Field meanings, units and roles belong
to the catalogue. Arbitrary first-N sampling and LIMIT solely to shorten an overview
are forbidden by the model/tool instructions. SQL summaries arrive with the first
model preview so later failures and unknowns can be included without continuation.

The renderer formats every displayed projected value. It neither selects relevant
observations nor creates a semantic summary. There are no nested-item/character
sampling limits. Complete shallow SQL groups can stay inline; deeper structures and
explicit details become complete labeled records. Large results use the existing
file threshold. A summary-only view retains full SQL rows, skips their display work,
and still includes coverage/failure diagnostics. Refs are suppressed recursively
in display, including aliased refs and recursive JSON edges; the retained SQL rows
and resident graph are unchanged. Coverage counts and failure reasons remain visible.
Decimal unit conversion is deterministic; only display precision changes. Auto columns
whose keys end in `_bytes` use GiB; explicit column metadata can retain exact bytes.
Other numeric columns retain their values. Unknown values are never replaced by zero.

Byte display precision lives in `agent.e0.presentation` in config.yml. Obsolete
`nested_preview_items` and `nested_preview_chars` are removed. Telegram uses
`reply_table_width_chars` to choose between narrow grids and labeled records;
`reply_table_page_rows` still controls paging. The same `reply_file_threshold_chars`
total response budget applies to tables and other forms; a rendered table page must
also fit `reply_chunk_size` intact. Wide cells cannot create unbounded
padding/separators. Oversized pages use full-file delivery. Explicit rack-server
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

Available infrastructure sources are unchanged. Host HARD state, services on
monitoring-only targets and today's raw logs are unavailable. `/live_crit` and
matching deterministic routes state these boundaries; no old structure supplies
the missing values. No new Redis inventory, SQLite store, source,
periodic refresh or E1/E2 runtime is introduced.

## DuckDB query execution

The nested topology2 object remains authoritative. A query pins its resident
generation, opens an isolated in-memory DuckDB connection, and creates only
SQL-referenced relations. These are request-local projections, not another
resident graph. Static relation schemas and nested STRUCT/MAP/LIST types derive
from the same topology2 declaration. Recursive objects retain complete JSON at
recursive edges and are independently traversable as typed rows via parent_ref.

A typed query plan contains final `sql`, optional positional `parameters`, an
optional static `live` selection of owner refs, and optional named `summaries`.
All statements bind before source reads. The Live selection resolves all static
identity candidates in SQL. The executor deduplicates contributing sources,
reads each configured source batch with one real Livestatus request, decodes
observations through the existing catalogue/component projectors, then runs
final SQL and summaries over the same observations. Source operations are never
SQL UDFs. Existing direct `Snapshot.request()` properties remain available to
non-tool consumers and retain their fresh-per-access behavior.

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
before closing its connection. Every connection/projection is discarded after
result materialization. Cursors and rendering reuse retained results without
another source call. Summaries are rendered from retained SQL rows too.

E0's prompt forbids mechanical tool cascades and requires one complete SQL plan
per substantive question. New meaningful investigations and rejected-query fixes
remain valid. No additional LangGraph workflow or evaluator layer is introduced.
