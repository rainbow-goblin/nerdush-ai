# Cypher infrastructure queries (1.1.24)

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

Full model inputs, including this tool description and its capability index,
can be inspected with [prompt diagnostics](prompt-logging.md).

## Source options and retained row shapes

The procedure registry publishes accepted option keys in both discovery and the
compact model index. The same keys validate execution. Options are specific to
each procedure: `infrastructure.problems` accepts `severity`, `actionable` and a
single `host`; native `infrastructure.collection` also supports `hosts` where
applicable. A rejected option is an execution-contract error, not a source outage.

`topology.result` preserves the original `RETURN` columns and their nested values:

| Original projection | Reading a saved field after `YIELD row` |
| --- | --- |
| `RETURN row.name AS host` | `row.host` |
| `RETURN row` | `row.row.name` |
| `RETURN row AS check` | `row.check.name` |

Read the returned column names and record shape before projecting. `UNWIND`
requires a list; a single record is accessed with dots. These transformations
read all retained rows without recollection and retain original evidence times.
Query-local inferred field metadata is copied before adding schema defaults;
reusing a selection does not mutate its original column semantics.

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
`tools.query_infrastructure.description` and `query_guides`. Registration appends
an index of every generated type, relationship and installed collector collection.
`topology.schema(type)` or `topology.schema([types])` returns the full fields, units,
enums and relationship paths; `topology.catalog()` still returns everything.
`infrastructure.capabilities()` describes source state/options and discoverable
recipes; `infrastructure.guide(topic)` loads the configured domain instructions.
No schema field or collected observation is excluded to reduce prompt size.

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
- `YAML/prompts/e0_contract.yml`: compact model guide and detailed recipes;
  registration adds the generated capability index.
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

## Declared numeric measurements

`CALL infrastructure.metricSchema() YIELD row RETURN row` exposes the shared
semantic catalogue's metric key, semantic field, family, source service bindings,
unit scaling and observation window. Definitions live in
`YAML/semantic-fields.yml` and the existing component declarations in
`YAML/queries.yml`. Numeric performance fields of CPU, memory, GPU, disk I/O,
filesystems, interfaces and sensors generate public IDs, columns, selectors and
units. Another metric family requires catalogue declarations, not a question route.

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
Host selectors resolve through the shared identity resolver before row matching.
Aliases/IPs of one asset share a target; an ambiguous target never causes a fleet
read. `target_resolutions` retains each requested selector's resolution; the existing `target_coverage` remains a list of canonical targets. Component
metrics retain device identity, service, check time, original unit and quality
issues. Checks observed at different times remain separate rows.

## Source acquisition and time windows

`infrastructure.collection` accepts `host` or `hosts` (mutually exclusive),
`columns`, `freshness`, `time_range`, `selector` and `table` where applicable.
Verified duplicate targets are collected once; unresolved targets retain their
own issues while successful targets remain available. Existing configured
target/source budgets continue to apply. Selectors reach the retained validated
backend, never an arbitrary command or RPC.

The configured collector catalogue exposes the existing Linux diagnostic
operations, fixed NETCONF operations, sanitized pfSense sections and network
probes. These source observations do not mutate the pinned graph. Nested raw RPC
text requires explicit conversion before arithmetic; canonical graph quantities
already have declared types and units. pfSense firewall/NAT/aliases remain passive
configuration, without inferred host ownership or service roles.

Livestatus `log` supports the declared integer Unix-second event-time binding.
`time_range:'today'` uses `agent.infrastructure_query.timezone`; `1h`/`2d` use exact
elapsed bounds. The source receives both bounds and the canonical host constraint.
Saved results retain the queried window. Other tables reject time windows without
an event-time binding; SSH syslog remains a distinct bounded/deduplicated source.

## Time, statistics and quantities

`infrastructure.functions()` reports executable names, arities and aggregate
status from the runtime registry. `datetime`, `date`, `timestamp`, `duration` and
`duration.between` return documented serializable temporal maps. A query pins one
clock, and elapsed duration respects timezone offsets and DST. Months do not imply
an invented number of seconds. Use `.epochSeconds`, `.epochMillis` or
`.totalSeconds` explicitly.

`percentileCont(value,fraction)` interpolates and `percentileDisc` chooses an
observed value, ignoring nulls while preserving missing-source coverage. The
fraction must be constant/parameter based in `[0,1]`. This computes statistics over
the acquired observations, not an unsampled historical time series. `log`,
`log10`, `exp`, `infra.percent(numerator,denominator)`, `infra.dbm(milliwatts)` and
`infra.milliwatts(dbm)` support numeric calculations. Nonpositive logarithms,
zero percentage denominators and nonpositive optical power return unknown.

Compatible arithmetic and aggregates retain units and source-backed operands,
without relabelling derived results as an original host field. Aliases and saved
result reuse retain that metadata. The shared quantity registry in
`YAML/standards/interface.yml` defines time, percent/ratio, temperature, current,
voltage, power and dBm display/conversion. It cannot infer a unit from a caption.

## Conservative predicate pushdown

`agent.infrastructure_query.predicate_pushdown_enabled` controls transport
optimization. The compiler reads the existing Cypher WHERE AST; it does not
recognize questions or invent filters. The original WHERE still executes locally.
Only a sole live native collection with an explicit projection entirely made of
declared non-null required native identifiers qualifies. Predicates must consist
entirely of equivalent string equality with AND/OR. Host normalization, time
windows, mixed providers and arbitrary expressions use the original path.

Numeric/optional columns do not acquire a non-null guarantee from their declared
type. For example, states `[2,null,0]` filtered with `state=2` must retain unknown
predicate coverage and partial completeness; this condition stays local. Nullable
projected fields also prevent optimization, since excluding a false row could
otherwise erase an acquisition diagnostic. Unsupported conditions fall back
without limiting or discarding the selection. Source failures remain visible.

Executable typed collections are entry lists: `UNWIND i.addresses AS a` followed
by `a.key` and `a.prefix`. The catalogue also retains storage_type for typed maps.
`keys(i.addresses)` and `infra.inCidr(a,...)` are type errors; use
`infra.inCidr(a.key,...)`. IN_SUBNET traverses legacy network_id and each observed
address/prefix attachment, with original attachment evidence. IPv4 and IPv6 are
supported; an unknown prefix establishes no subnet membership.


## Retained handles and delivery in 1.1.64

A retained result advertises its canonical `result_ref` and a shorter `result_handle`
(`r:` followed by twelve hex digits). Copy either exact value into result procedures
or final selections. Handles are scope-bound, survive an archived selection and
never trigger fuzzy UUID recovery. Metadata is queryable with
`CALL topology.result($ref,{metadata:true}) YIELD row RETURN row.metadata`.
The model-facing observation envelope references that full retained metadata;
its absence from the preview does not mean missing source evidence.

`presentation.start_row` is an explicit delivery offset over the complete selected
rows. For a continuation of the same view use the committed previous delivery
count and keep the full selection and stable ordering. It does not change source
cardinality or replace paging with a sliced result.


### External network diagnostics

Use public address registration and configured endpoint checks through the same
query boundary and retained selections:

    CALL infrastructure.ipRegistration($ip) YIELD row RETURN row
    CALL infrastructure.networkProbe($target, $operation, $options) YIELD row RETURN row

RDAP reports the registry, allocation range and available registration names.
Use the existing DNS tool in reverse mode for PTR. Neither lookup determines
reachability. Both Cypher procedures honor the top-level address-family policy.
Read acquisition uses the source cache and observation timestamps. Freshness
`live` bypasses a cached response and still honors probe throttling.
Freshness `snapshot` disallows these external source procedures.

Set `topology.external_network_diagnostics.targets` under the organization's
topology configuration for active checks. The key is one exact public IP or
fully qualified DNS name. Each value declares `address` (a single public IP),
`ports` (up to eight expected TCP service ports) and an optional fixed HTTPS
`path` (defaults to `/`). A literal key must equal the address. DNS names are
pinned to their declared address for the check. The shipped configuration
contains no active targets. External probes honor
`agent.context_broker.collector_sources.network_probe`.

| Operation | Scope and result |
| --- | --- |
| `ping` | ICMP echo observations from monitoring. Optional `count` is bounded by the existing probe policy. |
| `mtr` | A path report from monitoring. Optional `count` is bounded by the existing probe policy. |
| `tracepath` | One path check from monitoring. |
| `http` | HTTPS status, time and certificate verification for the configured path. Defaults to port 443, which must be listed. Optional `port` must also be listed. |
| `nmap` | TCP states for the configured expected ports on the single endpoint. Optional `port` selects one of them. |

For `mtr` and `tracepath`, `success` reports whether the command exited
successfully. Check the path output to establish whether the destination was
reached. Incomplete output may leave destination reachability unknown.
