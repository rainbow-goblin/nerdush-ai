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

The following guide is the actual YAML tool description. Registration appends
ALL authoritative types/fields/enums, including the generated `SourcePatch`,
relationship paths and installed collector collection names. This catalogue is
generated from the same declaration used for validation, not maintained by hand.

Read-only Cypher over a pinned resident topology generation, explicit registered source procedures and complete saved selections. Supply one query, an optional parameters map and freshness=auto|snapshot|live for source CALL defaults. MATCH always reads resident inventory; live freshness does not refresh it. This is a documented read-only Cypher subset executed in memory, with no Neo4j server, APOC or write clauses.

SCHEMA AND POPULATION
The complete generated catalogue of ALL declared record types, fields, enums, SourcePatch fields and relationship paths is appended below. Use these exact names and case. Host contains only registered canonical assets, independently of source freshness; MonitoringTarget contains unregistered/rejected monitoring identities. Collector collection 'hosts' can include monitoring-only rows: use it explicitly for monitoring scope. Host.machine_type is physical|virtual|unknown; Host.device_type is the equipment role; Host.checkmk_address is the Checkmk address. Host.type and Host.is_physical are invalid. An unknown-field error does not mean the graph is unavailable. A valid absent field is null; never fabricate it or convert unknown into false.
CALL topology.catalog() returns the complete executable catalogue and installed collections.
CALL topology.schema('Host') returns all fields of the specified declared type; omit its argument for all types.
CALL infrastructure.schema('services') returns declared/dynamic fields by provider, logical fields and discovery failures. Do not invent collector collection names or Checkmk fields; use these declarations.

GRAPH MAPPING
A declared nested record is another node; every typed map/list entry is a node with virtual .key (map key/list index). Access a single record using dots (h.hardware.memory.usable_bytes). Expand typed collections with UNWIND h.hardware.disks AS d or MATCH (h)-[:HAS_DISK]->(d:Disk). Do not access a collection as if it were a single record. Scalar lists and plain scalar maps stay values. Record containment generates HAS_<FIELD_UPPER> edges: Host-HAS_HARDWARE-Hardware-HAS_MEMORY-Memory, Host-HAS_NETWORK-NetworkSection-HAS_INTERFACES-Interface, Dataset-HAS_FILESYSTEMS-Dataset. Shortcut edges HAS_PORT, HAS_INTERFACE, HAS_DISK, HAS_GPU, HAS_ZFS_POOL, HAS_SOURCE and HAS_SERVICE start at Host; see the generated paths below. LLDP connects Port or Interface nodes only when observed peer host AND port resolve uniquely; unresolved observations remain visible in Port.lldp_neighbors and issues. IN_SUBNET follows Interface.network_id to Subnet. No guessed topology edges. Returning a node includes its label, key and properties; prefer explicit scalar projections for tables.

QUERY GRAMMAR
MATCH and OPTIONAL MATCH support node labels/property maps, directed or undirected relationships, comma-separated patterns, relationship-type alternatives and paths p=(...)-[:TYPE*1..5]->(...). Bind hosts and peers explicitly for ownership; there are no implicit host/parent aliases. WHERE supports =, <>, !=, <, <=, >, >=, AND/OR/XOR/NOT, IS NULL/IS NOT NULL, IN, CONTAINS, STARTS WITH, ENDS WITH, and =~ (full regular-expression match, case-sensitive unless (?i) is supplied). NULL follows three-valued logic and WHERE selects only true; uncertain predicates are reported in coverage. OPTIONAL MATCH preserves unmatched input bindings with null. Parameters use $name and the separate parameters map; never interpolate user identifiers into query syntax.
UNWIND expands lists; WITH projects/transforms pipeline scope, groups and filters; RETURN sets final columns. AS assigns a column name. DISTINCT deduplicates complete values or graph identity. ORDER BY sorts the complete selection, supports multiple expressions and ASC/DESC (null last ascending, first descending); SKIP and LIMIT apply after selection/aggregation, only when explicitly requested. No implicit data limit. UNION deduplicates; UNION ALL preserves duplicates. Branch column names/order must match. CALL { WITH h ... RETURN ... } supports correlated read subqueries. EXISTS { MATCH ... } supports graph-only existence tests.
Expressions include strings/numbers/booleans/null, lists/maps, arithmetic + - * / % ^, indexes/slices, CASE WHEN ... THEN ... ELSE ... END, map projection h{.name,.machine_type}, list comprehensions [x IN list WHERE predicate | expression], any/all/none/single(x IN list WHERE predicate), and reduce(total=0,x IN list|total+x). Aggregates: count(*), count(value), count(DISTINCT value), sum, avg, min, max, collect, stDev, stDevP; each supports DISTINCT except count(*) and ignores null values. Nonaggregate RETURN/WITH expressions are grouping keys. Mixed aggregate expressions may use only constants, parameters and explicitly projected grouping keys; project complex keys with WITH first. count and sum of empty input are 0; collect is []; avg/min/max are null. Use count(field) beside sum(field) to distinguish known inputs from unknown measurements.
Pure functions: coalesce, size, length, head, last, keys, properties, labels, type, nodes, relationships, startNode, endNode, elementId, toLower, toUpper, trim, ltrim, rtrim, toString, toInteger, toFloat, toBoolean, abs, ceil/ceiling, floor, round, sqrt, substring, split, replace, reverse, range. infra.inCidr(ip,cidr) tests an address; infra.perf(perf_data,metric_name) reads retained performance data. Unsupported syntax/functions fail explicitly; CREATE, MERGE, SET, DELETE, arbitrary procedures and hidden external I/O are unavailable.

SOURCE PROCEDURES
CALL infrastructure.collection('services', {freshness:'live', host:$host, columns:['host_name','description','state','last_check']}) YIELD row RETURN row.host_name AS host, row.description AS service, row.state AS state
The first argument is a declared collection; optional options: freshness, host, time_range, columns. columns is a list of declared FIELD PATHS, not executable expressions; apply calculations in RETURN. Omitted columns requests provider-declared fields. Remote collectors require an explicitly resolved host; unsupported historical windows or disabled sources return specific gaps. Procedure arguments must be constants or parameters, not row-dependent expressions; acquisition happens once per CALL, not once per MATCH row. Use CALL before MATCH when correlating source rows. New acquisitions are explicit; saved selections never reread sources.
CALL infrastructure.problems({severity:'all', actionable:false, host:$host}) YIELD row RETURN row
Options are severity=all|warning|critical, actionable=boolean and optional host. Default semantics follow configured problem defaults. all includes WARN/CRIT/UNKNOWN and host outages; actionable=true selects HARD, unacknowledged, outside downtime. Use false unless exclusion is requested. Problems require current monitoring, not snapshot.
CALL topology.result($ref) YIELD row RETURN row.host AS host ORDER BY host
Loads ALL retained rows in the current scope, not the preview. ref='previous' is supported only when the previous-selection catalogue identifies one result. Use two result CALLs and WHERE a.host=b.host for joins; UNWIND/list predicates, correlated subqueries and UNION cover further local combinations. Invalid/expired references are explicit errors. Reuse an already suitable result_ref directly; do not repeat its sorting solely for presentation.

SOURCE PATCHES AND RAW DATA
Host.sources entries are SourceEvidence, keyed by source name. .patch is a declared SourcePatch with canonical Host-shaped contributions; .raw is sanitized typed source data; .metadata and .coverage retain collection evidence. They are not additional registered Hosts. Canonical Host values may differ from a patch; Host.resolution retains selected origins/conflicts. Inspect a source explicitly:
MATCH (h:Host)-[:HAS_SOURCE]->(s:SourceEvidence) WHERE s.key='ansible_facts' RETURN h.name AS host,s.key AS source,s.patch.os.product AS os,s.patch.os.version AS version ORDER BY host
MATCH (h:Host)-[:HAS_SOURCE]->(s:SourceEvidence) UNWIND s.raw.objects AS o UNWIND o.fields AS f RETURN h.name AS host,s.key AS source,o.source_path AS path,f.key AS field,f.value_type AS type,f.text AS value
Use the actual ExtensionValue typed field from the catalogue; SourcePatch has every declared canonical contribution branch. Source copies do not inflate unbound canonical label scans; traverse HAS_SOURCE explicitly for patch hardware. Publication/execution time is not the original observation time.

EXAMPLES
MATCH (h:Host) RETURN h.name AS host,h.machine_type AS machine_type,h.device_type AS device_type,h.checkmk_address AS ip ORDER BY toLower(host),host
MATCH (h:Host) WHERE h.machine_type='physical' RETURN count(h) AS hosts,count(h.hardware.memory.usable_bytes) AS known_ram,sum(h.hardware.memory.usable_bytes) AS ram_bytes
MATCH (h:Host) OPTIONAL MATCH (h)-[:HAS_DISK]->(d:Disk) RETURN h.name AS host,count(d) AS disks ORDER BY host
MATCH (h:Host)-[:HAS_INTERFACE]->(i:Interface) UNWIND i.addresses AS a WITH h,i,a WHERE infra.inCidr(a.key,$cidr) RETURN h.name AS host,i.name AS interface,a.key AS ip,a.prefix AS prefix ORDER BY host,ip
MATCH (a:Host)-[:HAS_PORT]->(p:Port)-[:LLDP]->(q:Port)<-[:HAS_PORT]-(b:Host) RETURN a.name AS host,p.name AS port,b.name AS neighbor,q.name AS neighbor_port ORDER BY host,port
MATCH (h:Host)-[:HAS_ZFS_POOL]->(p:ZfsPool)-[:HAS_FILESYSTEMS*1..16]->(d:Dataset) WHERE d.nfs_export=true RETURN h.name AS host,p.key AS pool,d.key AS dataset ORDER BY host,pool,dataset
CALL topology.result($left) YIELD row AS a CALL topology.result($right) YIELD row AS b WHERE a.host=b.host RETURN a.host AS host,a.ram_bytes AS ram_bytes,b.state AS state ORDER BY host

RESULTS AND EVIDENCE
Read execution_status, coverage, freshness, observations, source_attempts and issues independently. Unknown observation age remains unknown. Failed source acquisition or unknown predicates do not prove absence. Per-cell operand lineage survives calculations, joins and grouping. The bounded preview is for the model; result_ref retains the complete selection for presentation. Never compute totals from preview rows or ask the user to paginate a list merely to render it. Select the returned reference and presentation.delivery=all when the user requested every row. Runtime work/size/deadline bounds are configurable and fail explicitly rather than silently truncating data.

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
