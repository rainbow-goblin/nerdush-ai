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
