# Infrastructure query standard

Version 1.0.88 replaces model-facing extended LQL with a read-only Cypher
interface. See [the full Cypher contract](cypher.md) for syntax, every procedure,
source patches, retained-result joins, examples, bounds and compatibility.

The public tool is `query_infrastructure(query, parameters={}, freshness=auto)`.
Deterministic NLP actions and `/live_crit` use the same service and retained
result lifecycle. MATCH reads one pinned resident generation; explicit source
CALLs use installed adapters, configuration and source priority.

`YAML/standards/interface.yml` owns argument/result/observation schemas.
`YAML/prompts/e0_contract.yml` owns detailed model instructions and examples.
Registration appends every authoritative type, field, enum and relationship,
including every generated SourcePatch field. `YAML/standards/query.yml` is now
private adapter/native acquisition grammar, not the public query language.

Read execution_status, coverage, freshness and preview independently. Results
retain complete rows under a scoped result_ref; model preview never becomes a
basis for whole-population calculations. The renderer consumes ready selections
and honors explicit complete delivery. Missing fields and unavailable sources
remain evidence gaps, with original source times and per-cell lineage.

## Answer responsibility

The E0 model interprets the question and conversation, including entity roles,
relationship direction, selection scope, metrics, time windows and presentation.
The runtime does not infer a parallel request contract from names, catalogue
aliases or regular expressions. A server mentioned as an NFS source need not be
a client row in the answer. Unresolved host/domain ambiguity requires a model
clarification before acquisition.

Final answer repair checks declared schemas, scoped result references, column
keys, summary keys and scalar fact paths. It does not judge prose numbers,
require every mentioned host or metric, demand a table from keywords, or attach
unused query results. Metric acquisition still validates explicit metric IDs,
source units and provenance and reports coverage gaps for the model to assess.

Typed Host locator lookup defaults to the existing `reference` namespace, which
contains canonical names, aliases and observed IPs from the same host index used
for source resolution. Other kinds retain their `name` default. An explicit
namespace or scope is never replaced by a fallback. Exact entity references
continue to resolve against the pinned generation without granting a transport
target.

With YAML profiles enabled, primary columns come from each selected profile's
bindings or its explicit custom columns/details. Shared `presentation.columns`
and per-result `result_columns` are compatibility declarations for disabled
profiles. If both paths are supplied, `choose_profile_or_explicit_columns`
reports the selected profile and exact conflicting schema paths. The model can
repair that declaration while preserving the saved result and requested fields;
runtime does not choose a replacement layout or reacquire data.

The renderer honors explicit row and delivery declarations. Referencing a
scalar fact preserves its source without implicitly selecting a table. An
unrecoverable structural or model-context failure produces an explicit notice,
never an automatically chosen last query. Existing saved results remain
compatible; legacy inferred request-contract metadata is ignored. Improving
semantic correctness belongs in existing YAML prompts and evaluations.

## Search completion and retained delivery

The configured search budget now reserves a separate model call for the final
structured answer. A runtime ledger describes executed query results, their
retained cardinality, completeness, coverage and cache replays. It does not choose
a source, an answer or a fallback selection. At the search limit only the answer
schema remains available; the model selects suitable evidence and explains
specific gaps.

The compact catalogue preserves YAML field descriptions and units and publishes
separate query-guide, presentation-profile and source-collection namespaces.
Static hardware inventory and component observations have different meanings.
An empty dynamic provider probe does not invalidate another provider's declared
collection schema.

The model result token setting is a preview target. Mandatory execution and
coverage metadata may use the actual remaining candidate window, while preserving
the configured reserve. Results delivered in one tool batch share that window.
Original rows and metadata remain intact under the scoped `result_ref`.

Read omitted metadata without reacquiring a source:

```cypher
CALL topology.result($ref, {metadata:true}) YIELD row
RETURN row.metadata.coverage AS coverage, row.metadata.issues AS issues
```

Project only the fields needed; returning the entire metadata record can exceed
the preview again. This view has the same request-scope checks as retained rows
and cannot be combined with `record_view` or `details`.

Set `presentation.page_size` to request a first page, while retaining the complete
selection for subsequent pages. A Cypher `LIMIT` limits the selection itself.
Explicit `preserve_columns` also applies to named presentation profiles. Profiles
declare aliases and optional fields; semantic selection and requested fields
remain the model's responsibility.

Source attribution follows projected fields and predicates. Passing a node alias
through `WITH` does not read its unrelated inventory branches. Native transport
failures, parser warnings, source freshness, query errors and search limits remain
separate evidence axes.


