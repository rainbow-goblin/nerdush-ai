# Observations and final presentation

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
provenance conservatively. Evidence IDs are retained with the existing
request-scoped result registry; this release does not create a durable incident
evidence store. A future SSH collector can use the same adapter with genuine
measurement/acquisition times and explicit failure records.

## Final answer and delivery

`finish_answer` is a terminal tool whose arguments use the existing AnswerDraft
contract. It selects returned `presentation.result_refs`, optional columns and
explanatory content. `return_direct` ends the model/tool loop; rendering does
not require another model call. Instructions live in `prompts/finish_answer.yml`, selected by
`agent.e0.finish_answer_file` in `config.yml`.
Natural conversational answers and the previous structured final-answer path
remain supported. There is no universal requirement to answer in JSON.

Only explicitly selected results are attached. Intermediate discovery results
are never automatically appended. Invalid or expired references preserve the
explanation and disclose the unavailable result; unavailable columns normalize
to valid selected fields rather than discarding the entire answer.

The renderer reads full retained rows, not the model preview. It recognizes
monitoring records from source fields and applies the state-circle/Host/Age/
Details policy irrespective of model-provided column labels. The default hides
Service. Byte display gains sufficient precision when rounding would hide a
real difference. Column equivalence and constants are checked against complete
original values before formatting. Different properties with coincidentally
equal numbers are not deduplicated. Plain-text tables use only explicitly
configured semantic aliases for column deduplication.

`RenderedAnswer` remains a string for callers/history but carries request-local
table policies and delivery intent into Telegram. The policies survive streamed
graph responses and freeing source results. Telegram does not re-run source
comparisons on rounded cells. A plain-string fallback remains available.

`presentation.delivery=page` delivers the configured first page;
`presentation.delivery=all` delivers the selected complete rows within the
existing message-per-batch cap. The configured large-result threshold still
asks for a delivery choice. Further rows remain retained, and cancellation on
session changes still interrupts an active send or rate-limit wait. Complete
selection and complete Telegram delivery are separate facts.

## Appearance

All new human-facing forms, translations and display policy are in
`presentation/telegram.yml`: `observations.*`, `observation_display`,
`monitoring`, `table_rendering`, and `table_rendering.equivalent_columns`.
Existing general field captions remain in `presentation/answers.yml`.
Templates define HTML/Markdown appearance and wording. Code performs source
adaptation, exact comparisons, escaping, bounds, freshness and cancellation.

Unknown source age, failed reads, stale observations, explicit selection limits
and uncheckable filter inputs are displayed without relying on the model to
remember them. Repeated identical metadata notices are emitted once.

Telegram retains only the observation metadata and target identities needed for
notices. Before the initial send and each continuation it reassesses the original
source times, emits changed notices within the same message cap, and does not
recollect the source. Notice fragments also honor cancellation and resume after
a bounded batch; unchanged notices are not sent again.
