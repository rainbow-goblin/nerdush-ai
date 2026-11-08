# Observations and final presentation

## General host status

The E0 prompt directs a general host-status request to the native `hosts`
collection first, for the complete requested set. Host UP/DOWN/UNREACHABLE and
service severity are separate facts. A successful empty problem selection means
no matching problems in that scope; it does not determine host reachability.
The `host_status` query guide covers checked-state flags, original check times,
compact numeric metrics and retained-result joins. Explicit source columns avoid
collecting unrelated inventory. Interpretation and evidence selection remain the
model's responsibility; no question classifier or answer-completeness gate was
added.

The `host_status` presentation profile keeps one row per host: host, availability,
CPU percent (or separately labeled one-minute load), used RAM percent and compact
WARN/CRIT counts when selected. UNKNOWN counts and unknown measurements remain
distinct from zero. The explicit `host_state` value format uses the existing YAML
value-label registry and preserves numeric source values in retained evidence.
Missing optional readings do not remove a host row or invalidate known state.
Raw multiline findings belong in declared Details. Acquisition time never
replaces measurement time, and reformatting does not make a stale result fresh.

This layout applies when the model selects the profile. Local regression tests
exercise its query, evidence and transport contracts; they do not establish live
model acceptance. The `/live_crit` command and its presentation are unchanged.

## Shared observation mechanism

The active topology, monitoring-problems and free-form Livestatus tools use
`nerdush.observations`, independently of the retired `nerdush.evidence` resolver.
No collector, broker, classifier, database or SSH execution path is introduced.

## Observation contract

Rows retain their original names, values and exact numeric representations.
The `observations` envelope has schema `nerdush-observations/v1`:

- `groups`: acquisition metadata shared by an actual read or attempt. An
  exceptional per-row Checkmk time inherits the shared group through
  `parent_evidence_id`; it does not repeat all source metadata for every cell.
- `default_evidence_ids` and `row_overrides`: default provenance and sparse
  per-row/per-cell exceptions. Null returned values are `unknown`; fields absent
  from the projection are `not_requested`, not evidence that a device is absent.
- `columns`: known original paths and units. A quantity remains in its original
  unit until display; model declarations cannot replace its retained value.
- `assessments`: source age and freshness evaluated at the stated UTC time.
  Renderers recompute these from original timestamps rather than trusting a
  frozen age. Preview assessments are refreshed when a page is produced.
- `selection`: selected row count, known matched row/input counts, explicit
  selection limits, execution completeness and unknown filter inputs. A query
  completing successfully does not imply complete inventory coverage.

Acquisition (`direct`, `cache`, `resident`), availability (`present`, `unknown`,
`not_requested`, `source_failed`, `not_applicable`, `absent_by_state`, `truncated`)
and freshness (`fresh`, `stale`, `unknown`) are independent concepts. Failed
attempts still have an evidence ID, attempted time and reason.

`collected_at` describes retrieval/publication. `source_observed_at` describes
the underlying measurement. Publishing or reading a topology generation does
not establish when its inventory was collected; that age stays unknown until
the inventory source supplies a genuine timestamp. Monitoring uses each row's
`last_check`, not socket-read time or time spent in an alert state.

For non-aggregate `GET hosts/services` queries with explicit Columns,
Livestatus adds `last_check` as observation metadata when it was not requested.
It is not added to visible columns. Stats requests are unchanged: adding a
column would alter their grouping. Unknown age remains explicit for those
aggregate queries. The fixed problem queries also collect `last_check`.

Freshness tolerance lives in `agent.observations.freshness_max_age_seconds` in
`config.yml`; it is independent of snapshot refresh/cache-retention settings.
Unknown, invalid, naive or future source timestamps do not prove freshness.

Local `GET result` filtering, sorting, joins, unions and aggregation carry the
origin IDs of contributing rows. Joined direct field projections also declare
their cell's source. Derived calculations retain contributing selection
provenance conservatively. Evidence IDs remain with their selections in the
request registry and bounded session archive; this is not a durable incident
evidence store. A future SSH collector can use the same adapter with genuine
measurement/acquisition times and explicit failure records.

## Final answer and delivery

Every model final answer uses LangChain `ToolStrategy` with an
`AnswerDraftTransport` schema derived from `YAML/standards/interface.yml`.
The same schema is used for OpenAI and reserve providers; tool choice requires
a function call. The framework returns `structured_response` and ends the loop
without an extra model call. The runtime decodes it to the shared internal
`AnswerDraft`. Dynamic maps are transported as key/value arrays; runtime
diagnostics are excluded. There is no separately registered `finish_answer`
tool or legacy prompt file. Instructions live in `YAML/prompts/answer.yml`.
Ordinary prose, code and steps use the same schema with empty infrastructure
references and are rendered naturally.

The shared YAML declaration marks `AnswerContent.caveats` as runtime-owned.
It is excluded from the model transport schema, while internal compatibility
and runtime failure paths retain it. Coverage, freshness and delivery notices
come from retained results and actual execution records. A model attempt to
send the old caveats field fails structural validation and uses the existing
bounded repair path. Model analysis/recommendations use ordinary paragraphs;
their arbitrary prose claims are not semantically validated by this change.
For a failed infrastructure query with no selected result, runtime notices
retain the actual source error rather than inferring a failure from a preview.

Only explicitly selected results are attached. Intermediate discovery results
are never automatically appended. A selection-level fact (`facts.*`) also selects
its referenced record set for display; a queried scalar fact (`rows.0.count`, for
example) can still answer a count-only question without a redundant table.
References, columns and scalar fact paths
are validated before rendering. Requested tables and inventories must select
ready references and include rows, even when the preview has zero rows.
After an infrastructure query, an unreferenced prose-only draft uses the same
bounded repair path. The runtime does not guess which intermediate result to
attach. Selected records are displayed by default for every presentation purpose;
`include_rows=false` suppresses them only when `summary_columns` explicitly
selects a nonempty returned summary. An unselected or empty summary cannot hide
record evidence. Monitoring records use the existing coloured-circle, Host/Age,
full-width Details blockquotes with no separate Service column. Ordinary delivery
shows the configured first page and Next / All controls.
The same layout accepts a single projected typed Cypher record as well as scalar
columns. Recognition uses the serialized record shape and monitoring fields, not
the procedure label, column alias, source or wording of the question. Mixed record
types and extra projected columns retain their ordinary complete-column layout.
Unwrapping is for display only; saved results and their row counts remain unchanged.
`agent.e0.max_draft_repairs` bounds correction attempts. The repair prompt
contains the failed checks and a compact retained-selection catalogue; it does
not require another source read. Exhaustion produces an explicit answer-assembly
failure rather than a successful-looking explanation without the requested table.
This validates declared structure and references, not every sentence of prose.

Final selected results, including original rows, units, observation times and
coverage, are archived in the session Redis database. Only results referenced
by the final presentation or `content.facts` are archived; intermediate tool
results are released after the turn. The key contains a hash of the complete
tenant/chat/session thread ID, so a different session cannot use its references.
The archive survives worker restarts. `previous` names the last final selection
when that selection has one result. A compact schema/facts catalogue of every
retained final selection is added to the next prompt; `primary_result_refs`
identifies the last view independently of older full selections and descendants.
The catalogue includes generation and lineage; full rows stay outside
conversation/checkpoint history. Older selected references remain accessible within the configured count/size
bounds. Their source timestamps are never refreshed by a subsequent read.
Session reuse is explicitly marked in YAML notices, including on later Telegram
pages; the original observation groups and per-value freshness remain unchanged.

`agent.topology2_query` in `config.yml` configures the key prefix, idle retention
(`session_result_ttl_seconds`, default 3600), Redis I/O timeout, maximum saved
results and total bytes per session (currently 64 results and 128 MiB). Expired or unavailable archives
produce unavailable references rather than fabricated subsets. Redis failures
are logged and do not reject an otherwise completed answer. Explicit thread
clearing removes its archive. Runtimes without session Redis use a bounded
in-memory archive, which does not survive a restart.

Every full source/derived selection also exposes `facts.selected_rows`,
`facts.matched_rows`, `facts.distinct`, `facts.known`, `facts.numeric` and `facts.states`, computed
before preview truncation. `content.facts` entries declare a `result_ref`, scalar
`key`, label and optional byte units. Examples: `facts.distinct.host`,
`facts.states.2` for numeric service CRIT, and `rows.0.total_bytes` from a Stats
query. `facts.numeric.<column>.sum/min/max` reuses the query engine over all known
finite numeric values; known/unknown counts distinguish a partial known sum
from a complete total. Declared unknown sentinels do not establish distinct
identities. Zero and false remain known unless explicitly declared otherwise.
The renderer resolves the original scalar, formats it using YAML and
archives its source even when no rows are displayed. A scalar aggregate fact
need not attach a table; a selection-level count preserves its referenced rows
through the common formatter and pagination. Sums and averages must come from
the query, not manual addition
in model prose. This binds declared facts to evidence; it does not semantically
validate every arbitrary sentence written by the model.

General model transformations run in `query_infrastructure` before final presentation:
use Cypher `WHERE`, `ORDER BY`, aggregates and explicit `LIMIT`. A complete
retained selection can be transformed with `CALL topology.result($ref) YIELD row`.
An already suitable selection is referenced directly. Executable
`presentation.query` is not part of the model schema. Legacy `GET result` and
final-view helpers remain available to compatibility consumers.

Owner overviews can also declare `presentation.result_groupings` per selected
reference. Its keys specify the requested row entity; aggregate declarations
specify existing operands and supported operations. The runtime validates these
against the full saved input, compiles quoted identifiers into saved-result
Cypher, and materializes the view before final-answer validation. Invalid
declarations use the existing bounded repair path. No new source or model call
is needed for a valid declaration. The renderer receives computed rows and does
not infer the grouping from captions or question patterns.

The grouped selection embeds its complete input and group membership in
`group_details`. Session archival therefore preserves the original records
even after intermediate references are released. Details exposes the original
records for the displayed groups; its cursor still counts overview groups.
`facts.selected_rows` counts groups and `facts.input_rows` counts original
records. Null operands, input selection limits, coverage and original observation
times retain their existing Cypher semantics. Configured retained-result and
session byte bounds also apply to the embedded originals.

Infrastructure tool delivery preserves execution, availability, coverage,
freshness, preview, references and columns under budget reduction. After
metadata compaction, rows are added again while they fit. The full retained
result is unchanged; an impossible minimum envelope raises an explicit budget
failure. Older tool messages use the same envelope rather than legacy evidence
stubs. Previous-selection prompts retain compact coverage and freshness axes.

The orchestration trace, turn receipt and worker `/chat_status` expose
completion status (`valid`, `repaired`, `failed`, or deterministic), repair
count and rendered-row count. `TELEGRAM_DELIVERY` includes `request_id` and
actual shown/total counts, allowing answer assembly and delivery to be correlated.

Collection counts distinguish unknown coverage without losing confirmed matches:
`count_where` remains strict, `count_known_where` counts true predicates and
`count_unknown_where` counts unevaluable predicates. An unreported collection
remains unknown for all three; a recorded empty collection yields zero.

The renderer reads full retained rows, not the model preview. It recognizes
monitoring records from source fields and applies the state-circle/Host/Age/
Details policy irrespective of model-provided column labels. The default hides
Service. Byte display gains sufficient precision when rounding would hide a
real difference. Column equivalence and constants are checked against complete
original values before formatting. Different properties with coincidentally
equal numbers are not deduplicated. Plain-text tables use only explicitly
configured semantic aliases for column deduplication.

Comparison/detail purposes preserve requested columns, including constant
values. `preserve_columns` can request this for other views. Close byte values
gain decimal places up to `quantity_max_decimal_places` (default 6); if they
still collide, the YAML form adds exact source bytes. Comparison tables use
grids/panels. The delivery renderer does not infer constants from rounded
model-authored cells by default (`model_tables_contextual_constants: false`).

`RenderedAnswer` remains a string for callers/history but carries request-local
table policies and delivery intent into Telegram. The policies survive streamed
graph responses and freeing source results. Telegram does not re-run source
comparisons on rounded cells. A plain-string fallback remains available.

Delivery mode is determined from the original user message and `config.yml`.
`table_rendering.full_delivery_patterns` authorize `all`; explicit table or
inventory patterns use `telegram.delivery.default_table_delivery` (shipped as `page`). Other requests
use `page`. A model declaration alone does not override that policy.
With `telegram.delivery.auto_continue_all: true`, explicitly requested complete output continues through cancellable
batches, each respecting the message cap and rate-limit handling. Explicit
finite page requests remain bounded. Even large tables show the first page;
long unstructured answers can require an initial delivery choice. Session changes interrupt an active send or
rate-limit wait. Complete selection and complete Telegram delivery remain
separate facts, with actual delivered counts in the correlated trace.

## Appearance

All new human-facing forms, translations and display policy are in
`YAML/presentation/telegram.yml`: `observations.*`, `observation_display`,
`monitoring`, `table_rendering`, and `table_rendering.equivalent_columns`.
Full-delivery and explicit-table request patterns also live in that catalogue.
Existing general field captions remain in `YAML/presentation/answers.yml`.
Templates define HTML/Markdown appearance and wording. Code performs source
adaptation, exact comparisons, escaping, bounds, freshness and cancellation.

Unknown source age, failed reads, stale observations, explicit selection limits
and uncheckable filter inputs are displayed without relying on the model to
remember them. Repeated identical metadata notices are emitted once.

`table_rendering.coverage_detail: summary` is the default. It shows concrete
missing/uncertain counts with localized field names instead of recursively
printing internal coverage maps. `full` restores the detailed coverage map
for diagnostics; both modes retain the original metadata. Empty diagnostic
sections are omitted from summary notices. Schema-declared enum uncertainty
is counted separately from missing cells; `unknown` is not a known machine
classification merely because the cell is non-null. Unambiguous originating
field metadata follows column aliases and saved-result projections and selects
localized classification labels without changing raw values or host names.
Completed execution remains independent of object/field/predicate coverage.
Older archived results retain their original, potentially conservative status
and field counts; this release does not rewrite session archives.

Telegram retains only the observation metadata and target identities needed for
notices. Before the initial send and each continuation it reassesses the original
source times, emits changed notices within the same message cap, and does not
recollect the source. Notice fragments also honor cancellation and resume after
a bounded batch; unchanged notices are not sent again.

## Compact width and selected evidence (1.0.97)

The operator's `telegram.reply_table_width_chars` is a literal-grid budget,
shipped as 32. Wider projections use native wrapping records; no horizontal
column panels are emitted, even for preserved-column comparisons.
`telegram.delivery`, `compact_table_wrap_headers: true` permits long captions
to wrap within their own column when the complete data rows fit the budget.
Data rows are not split or truncated by caption wrapping. Set it to false to
use the existing wrapping-record fallback when natural caption width is too large.
`telegram.delivery.compact_table_columns` and `compact_table_cell_chars` control
the initial wide-record overview. All original cells remain in PendingReply.
A localized Details button/notice offers extra fields and complete values for the
latest delivered page. Details keeps the row cursor unchanged and expands future
Next / All pages without source or model calls. It remains available after a
small result's last row; expanded message fragments respect the existing batch,
retry, expiry and cancellation boundaries.

Acquisition rows are intermediates. Query projections and answer columns select
only fields needed by the current request, including necessary identifiers,
units and observation times. Transport changes layout, never invents data or
infers semantic relevance from rounded display values. Monitoring cards continue
to use their YAML forms and full Details blocks.

Selected record fields retain descendant cell evidence through wrappers and
saved-result transforms. Unknown collector parent groups no longer override
known original observation times of selected cells. facts.records describes the
unwrapped record population; facts.observation_rows counts row freshness. These
counts are distinct from evidence-group cardinality and preview/delivery size.

# Data definitions and derived provenance

`YAML/schema.yml` remains the authority for topology record fields, their
descriptions, references, collection keys and read-only query aliases.
`YAML/queries.yml` and `YAML/standards/collectors.yml` map source responses;
`YAML/standards/interface.yml` owns the exchange shapes. Presentation catalogues
own labels and layout. No additional field dictionary or semantic interpreter
is introduced.

The generated model catalogue preserves field descriptions, units, reference
targets and collection-key roles. Descriptive `alias_of` entries in the existing
`query_aliases` section resolve directly to one original field or the virtual
entry key. They are owner-scoped, cannot shadow a stored field, change its type,
units, reference, enum choices or unknown-value policy, and do not copy values.
Legacy names, source payloads, snapshot format and saved result columns remain
valid. Source contributions still inherit canonical Host forms through
`fields_from`; `SourceEvidence.contribution` reads the existing `patch` record.

SemanticView construction retains its canonical operand references in the
existing generation-local semantic index bundle. CPU and memory dimensions,
display devices, remote mounts/exports, storage facts, LLDP, placements,
monitoring dependency paths and subnet attachments resolve through these
references into the existing observation contract. Multiple supporting records
retain their sources and times. No query time is substituted for an unknown
observation time. Source contribution queries resolve their source-owned
coverage, independently of the preferred canonical source.

`semantic-fields.yml` continues to supply declared performance metric bindings
and legacy CLI definitions. It is not a second complete topology schema.
The legacy memory-total definition explicitly does not establish installed
capacity; installed and OS-usable capacities remain distinct canonical fields.

Prompt text lists accept strings only; malformed YAML text fails at loading
instead of emitting a Python mapping as an instruction. The model owns field
selection, roles, comparison categories and answer substance. Schema aliases
and provenance do not reinterpret user text or judge answer completeness.

Hidden Details preparation does not set the primary view's missing-value flag.
Missing-column notices follow explicitly selected columns; predicate and
execution gaps remain visible. Grid compression checks the complete supplied
column vectors. When prefix shortening collides, it preserves distinguishing
suffixes; when no unambiguous compact view fits, delivery uses the existing
full-record layout. Retained selections and Details keep full values.

Extensions belong in these existing declarations and consumers. CI checks
shipped field descriptions and prompt shapes, alias compatibility, domain
lineage, source isolation and display preservation. Meaning changes still
require source-backed review and model evaluation; structural tests are not
live model acceptance.

Repository maintainers review these declarations through the existing Git and
CI workflow. A collector change updates its source mapping and canonical field
description together; a query alias belongs beside its target's existing owner
and must preserve that target's meaning. Generated query catalogues and both
query executors consume the same declaration. CI enforces the structural
contract; maintainers review meaning and runtime evaluations check model use.
There is no separate dictionary owner or synchronization process.


## Refresh and model delivery in 1.1.64

`observations.refresh_stale_live` enables same-fact refresh attempts for stale
monitoring rows through the existing source engine. Auto collection of stale or
missing fields forces the selected backend to bypass its cache. Actual measurement
time must meet the freshness policy before replacement. An unchanged source
check, source failure or unavailable capability remains an explicit refresh gap.
This does not reschedule a Checkmk check or turn an independent measurement into
a new Checkmk state. Original observations and refresh references remain retained.

Model delivery references the full observations instead of repeating all origin
groups and freshness assessments. This representation policy has no arbitrary
size threshold; metadata remains available through the same scoped result.
Freshness status uses evidence selected by the result, not unrelated retained
origins. Detailed stale notices retain both host and check identity.

## Monitoring acquisition after a stale observation

Problem, native collection and metric readers request fresh Checkmk observations. If the
measurement remains stale or unknown, the acquisition layer executes the
applicable `refresh` bindings from the existing collector catalogue. Bindings
select fixed response columns and refer to native collection/component roles;
they do not interpret user text. Shared host methods are deduplicated and all
declared attempts finish before an unresolved refresh is returned.

Source dependencies expose `refresh_summary`, `refresh_evidence_result_ref`,
`refresh_previous_result_ref`, and, when available,
`refresh_current_evidence_result_ref`. Current context rows contain `host`,
`collection`, `record`, and `check_rows` referring to the original problem rows.
This context is evidence for the model to inspect, not proof that every requested
metric was supplied. Fresh direct measurements do not replace Checkmk states,
acknowledgements, downtime, or timestamps. The full history retains unsuccessful
methods; a current source view retains only its selected fresh origins.

The tolerance is source-specific. Optional native command overrides live in
`agent.observations.source_command_max_age_seconds`, keyed by exact command ID
before its arguments. The shipped daily HW/SW Inventory cadence does not make
other checks on that host fresh, and neither cadence nor acquisition rewrites
`last_check`. Unknown commands use the configured source tolerance. Missing
native metrics can request the same declared component readers even when the
native check itself is fresh. Native predicates/order/limits do not exempt
excluded stale input observations from the acquisition plan.
