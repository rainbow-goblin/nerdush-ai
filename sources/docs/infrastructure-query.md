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

The renderer honors explicit row and delivery declarations. Referencing a
scalar fact preserves its source without implicitly selecting a table. An
unrecoverable structural or model-context failure produces an explicit notice,
never an automatically chosen last query. Existing saved results remain
compatible; legacy inferred request-contract metadata is ignored. Improving
semantic correctness belongs in existing YAML prompts and evaluations.

