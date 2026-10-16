# Cypher infrastructure queries (1.0.92)

The public `query_infrastructure` interface accepts `query`, `parameters` and
`freshness`. It executes a documented **read-only Cypher subset** on resident
Python records, using their published indexes. No Neo4j database, new package or
container rebuild is required. Native Checkmk LQL remains private transport
syntax; the model-facing extended LQL interface is retired.

## Host classification

```json
{
  "query": "MATCH (h:Host) RETURN h.name AS host, h.machine_type AS machine_type, h.device_type AS device_type, h.checkmk_address AS ip ORDER BY toLower(host), host",
  "parameters": {},
  "freshness": "snapshot"
}
```

`Host` always denotes registered canonical inventory. `MonitoringTarget` is a
separate label. Explicit `infrastructure.collection('hosts', ...)` is a source
selection that may include monitoring-only objects. Changing freshness cannot
change the population of `MATCH (h:Host)`.

`execution_status: complete` describes successful query execution, including
queries that return missing cells or an undetermined classification. Read
`coverage.objects`, `coverage.fields` and `coverage.predicates` independently.
The compatibility `query_complete` flag still includes quality/completeness
checks and can be false for a successfully executed query. Source acquisition
failures remain explicit; hard execution bounds fail rather than discard rows.

Generation acquisition failures are selected from the query's actual read and
population dependencies, including predicates and empty inputs. Collection
dependencies come from the existing query catalogue; source-owned record kinds
declare their source in `schema.yml`. An unrelated DNS enrichment failure does
not invalidate a hardware/name selection. A DNS selection still reports its DNS
gap, even when it returns zero rows. Unknown failure scopes remain conservative.
LLDP diagnostics belong to traversed endpoints and possible incoming peers;
resolving the generation's adjacency does not attach unrelated owners' issues.

Network adapter queries correlate `Port` and `Interface` under the same `Host`
using their exact canonical `.key`, with an optional L3 match. Display names and
MACs are not unique keys. `Port` supplies MTU/driver; `Interface` supplies address
and prefix evidence. The executable adapter example is maintained only in the
tool contract below. Routes, configured DNS and LLDP use their own row entities.

Schema version 15 declares enum `unknown_values`, currently `unknown` for
`Host.machine_type` and `Host.platform`. Field counts report `present`,
`missing` and `uncertain`, with `known = present - uncertain` and
`unknown = missing + uncertain`. An arbitrary string `unknown` is not treated
as uncertain unless its originating field declares that meaning. The same
semantics inform `facts.known`; distinct values retain the original enum values.
`column_semantics` identifies unambiguous originating fields through aliases
and saved-result projections for coverage and localized display. Source rows
remain unchanged. Historical retained results keep their original metadata.

Full model inputs, including this tool description and its generated schema,
can be inspected with [prompt diagnostics](prompt-logging.md).

## Tool result cache

Configure result reuse in `sources/config.yml`:

```yaml
agent:
  tool_cache:
    enabled: true
    live_freshness_seconds: 120
    tools:
      query_infrastructure:
        enabled: true
        ttl_seconds: 30
```

`enabled: false` globally disables reuse. A tool override can disable one tool
or set its TTL; `ttl_seconds: 0` also disables reuse. A tool cannot override the
global disable switch or enable caching for a non-cacheable control operation.
TTL precedence is the per-tool override, then the collector's default freshness,
then `live_freshness_seconds`. Unknown policy keys fail configuration validation.
The policy applies at the shared execution boundary; `tools` can contain other
cacheable tool names, including `search_web`.

The cache belongs to one bot request, including its model/tool loop. It is not
shared between conversations, Telegram requests or workers. The key includes
the tool name and all resolved arguments (query, parameters and freshness for
infrastructure queries); this is exact argument reuse, not semantic matching.
Concurrent identical cacheable calls acquire once. A cache hit does not consume
the source-acquisition budget and returns the retained infrastructure preview.
Failed acquisitions are retried within the configured acquisition budget.

Expiry, disabled reuse and forced refresh produce new evidence with its own
hash and acquisition time. Earlier references remain readable; a new payload is
never checked against an earlier payload's hash. The retained-result lifetime
is independent from cache TTL. Expiry renews acquisition time even when the
new data bytes are identical. Hash verification still rejects corrupted evidence.

For a fixed resident generation and the same ordered query/parameters, selected
rows, columns and coverage remain equal when execution is repeated without the
cache. Fresh executions have different `result_ref` and acquisition metadata.
Explicit source procedures can observe changed live data after expiry; caching
does not guarantee that a changing source always returns the same observations.
The configured duplicate acquisition limit is 24, within the overall 24-call
budget, so cache expiry can trigger another acquisition in the same turn.

## Executable tool contract

The authoritative executable guide and query examples live in
[`YAML/prompts/e0_contract.yml`](../YAML/prompts/e0_contract.yml), under
`tools.query_infrastructure.description`. Registration appends all generated
types, fields, enum choices, SourcePatch fields, relationship paths and installed
collector collections from the same declaration used for validation. This document
does not maintain another copy of that prompt.

The [shared final-answer declaration](../YAML/standards/interface.yml) owns the
transport structure. [`YAML/prompts/answer.yml`](../YAML/prompts/answer.yml) owns
final selection instructions. `Presentation.columns` supplies shared preferences
over available keys; `result_columns` supplies exact per-result layouts and
`result_titles` optional headings. A singleton projected scalar alias can be used
as a fact key; a multirow selection requires an explicit scalar path or queried
aggregate. Schema-declared record-kind metadata distinguishes actual typed records
from ordinary maps, including saved-result aliases. Display overview paths and units
are operator configuration in [`YAML/presentation/answers.yml`](../YAML/presentation/answers.yml).

`Presentation.result_groupings` declares an owner overview over each selected
full result. The shared terminal schema owns grouping keys, aggregate operands
and operations. Runtime validates and materializes it through the existing
saved-result Cypher path before final-answer checks; it is not executable query
text authored inside the final answer. The complete input remains in Details.

`CALL topology.result($ref, {record_view: true})` unwraps a sole coherent typed
record and exposes its fields with original cell evidence. The default procedure
continues to return the original shape. For a grouped overview,
`CALL topology.result($ref, {details: true, record_view: true})` reads the embedded
original records without source acquisition. Unknown options, non-boolean
option values and Details on a selection without embedded originals fail
explicitly. Grouping a limited selection does not establish a global count.

Cypher saved-result transformations preserve original selection evidence,
coverage, limits and generation in their existing source dependencies. A single
input generation remains exposed at the result level even after the repository
publishes a newer generation. Combining different generations keeps each input's
generation explicit without claiming one common generation. Query execution or
table formatting does not refresh observations or fill fields omitted by an
earlier selection; select missing resident fields before presenting them.

## Local saved-result combinations

Inner join (many matches retained):

```cypher
CALL topology.result($left) YIELD row AS a
CALL topology.result($right) YIELD row AS b
WHERE a.host = b.host
RETURN a.host AS host, a.ram_bytes AS ram_bytes, b.state AS state
ORDER BY host
```

Left join, including unmatched hosts:

```cypher
CALL topology.result($left) YIELD row AS a
CALL {
  CALL topology.result($right) YIELD row AS b
  RETURN collect(b) AS right_rows
}
WITH a, [b IN right_rows WHERE b.host = a.host | b] AS matches
UNWIND CASE WHEN size(matches) = 0 THEN [null] ELSE matches END AS b
RETURN a.host AS host, b.state AS state
ORDER BY host
```

Anti-join:

```cypher
CALL topology.result($left) YIELD row AS a
CALL {
  CALL topology.result($right) YIELD row AS b
  RETURN collect(b) AS right_rows
}
WITH a, right_rows
WHERE NOT any(b IN right_rows WHERE b.host = a.host)
RETURN a.host AS host
```

Unknown keys follow three-valued logic. Incomplete/limited input scope and
source failures remain visible; an anti-join over incomplete inputs does not
prove global absence. `UNION` deduplicates full projected rows;
`RETURN DISTINCT a.host` after an inner join gives unique intersecting hosts.

## Scope, provenance and execution bounds

Queries pin one graph generation. Static reads never refresh sources. Acquisition
is once per explicitly declared `CALL`; arguments must be constant/parameter
expressions. Correlated read subqueries reuse already materialized procedure
inputs. Arbitrary Neo4j procedures and source reads inside EXISTS are unsupported.
Every operation validates schema names before executing resident expressions,
including empty graphs. Source output fields are validated against the acquired
full row schema and declared projection columns. Use explicit MATCH labels for
strict property validation. Schema/type spelling is case-sensitive; Cypher
keywords and function names are case-insensitive.

Calculation runs off the application event loop. Existing label and scalar
equality indexes narrow graph candidates; residual predicates still evaluate
with null semantics. Types without a complete label index use declared traversal,
including recursive datasets. LLDP Port and Interface endpoints resolve only
with unique host and endpoint evidence (names, MACs or reciprocal observations);
a numeric LLDP ID is never silently interpreted as an SNMP ifIndex.

Per-cell lineage records the operands used by expressions, grouping and joins.
The model preview retains every referenced cell origin and its parent origins.
Aggregation ignores nulls according to Cypher, but missing measured operands
remain explicit in coverage. Publication time never replaces source observation
time. Whole-node serialization excludes private runtime side tables.

Configured defaults are 256 KiB query text, 4096 expression nodes, 100,000 result
rows, depth 128, a 120-second deadline, 128 MiB per result, and 64 retained results
per active scope/session. These are explicit failure bounds, not sampling limits;
no visited-object quota or implicit LIMIT truncates data. Operator settings can
raise result byte bounds to 1 GiB. Model preview remains 50 rows by default and
is independent from presentation.delivery=all.

## Implementation and compatibility

- `topology2/cypher_parser.py`: lexer and immutable syntax tree.
- `topology2/cypher_graph.py`: typed node/relationship mapping and resident indexes.
- `topology2/cypher_runtime.py`: preflight validation, pipeline/expression execution.
- `infrastructure_query/cypher.py`: explicit procedures, source/result lifecycle,
  original observation lineage and read-only public boundary.
- `YAML/prompts/e0_contract.yml`: executable model guide; registration adds the
  generated full catalogue.
- `YAML/standards/interface.yml`: one argument schema for model and tool runtime.
- `YAML/standards/actions.yml`: deterministic actions and /live_crit use Cypher.

Private adapter projections continue using the existing typed acquisition
compiler and native Livestatus framing. Their regression tests remain as backend
checks. Public query_infrastructure rejects GET requests. The optional topology
tool accepts the same resident Cypher compiler with topology.schema/catalog/result
procedures; collector procedures belong to query_infrastructure.

Unsupported Cypher features (including writes, APOC, shortestPath, schema DDL,
advanced pattern comprehensions and arbitrary procedures) produce an explicit
error. This release does not claim full Neo4j Cypher compatibility.

## Declared numeric measurements (1.0.97)

`CALL infrastructure.metricSchema() YIELD row RETURN row` exposes the shared
semantic catalogue's metric key, semantic field, family, source service bindings,
unit scaling and observation window. Definitions live in
`YAML/semantic-fields.yml`; another metric family requires catalogue declarations,
not another question route.

```cypher
CALL infrastructure.metrics($metrics, {hosts:$hosts, freshness:'live'}) YIELD row
RETURN row.host AS host, row.load1 AS load1, row.last_check AS last_check
ORDER BY host
```

For example, parameters may bind metrics to `['host.cpu.load_1m']` and hosts to
the complete resolved target list. For a local transformation, supply
`result_refs:$refs` containing retained service rows with perf_data, host identity
and check time. It does not read sources again. Missing targets in retained inputs
are not treated as source-proved absence. `metric_coverage` retains explicit gaps;
`column_semantics.measurement` retains metric identity and source proof through
aliases. Unknown source units become gaps rather than mislabelled numbers.

Executable typed collections are entry lists: `UNWIND i.addresses AS a` followed
by `a.key` and `a.prefix`. The catalogue also retains storage_type for typed maps.
`keys(i.addresses)` and `infra.inCidr(a,...)` are type errors; use
`infra.inCidr(a.key,...)`. IN_SUBNET traverses legacy network_id and each observed
address/prefix attachment, with original attachment evidence. IPv4 and IPv6 are
supported; an unknown prefix establishes no subnet membership.
