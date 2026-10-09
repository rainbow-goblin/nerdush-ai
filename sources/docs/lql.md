# Historical LQL backend reference

Since 1.0.88, the public model-facing language is [Cypher](cypher.md).
The following syntax is retained solely for private adapter acquisition and
Checkmk transport regression/reference; do not send it to query_infrastructure.

# LQL queries and retained evidence

Version 1.0.67 keeps `query_livestatus` as the model's direct native Livestatus
interface. `query_topology` uses a documented compatible subset plus extensions
for static topology and already retained evidence. It does not implement all
Livestatus headers or tables. Selecting a static field never reads a Live
property, opens a socket, or refreshes a collector.

## Sources and common delivery

| Request | Input | Execution |
| --- | --- | --- |
| `query_livestatus` with native `GET services` | Checkmk monitoring | Existing socat-backed native query, source-side filtering/statistics |
| `query_topology`, `operation: query`, `GET hosts.hardware.disks` | Pinned topology2 generation | Pure typed traversal and local LQL |
| `query_topology`, `operation: result`, `GET result` | Complete retained rows | Pure local selection, metrics, statistics and optional combination |

All three use the existing rows/result_ref retention and preview mechanism.
A preview is not the entire selection. Derived queries resolve complete rows
under the current request scope; they do not consume only the preview or rerun
the original source query. References remain subject to the existing lifetime,
scope, retention count and byte limits. `operation: continue` still pages a
cursor. There is no new persistent database or DuckDB dependency.

## Topology/result language

The first line is `GET <declared.path>` for topology or exactly `GET result`
for retained rows. The plan is validated before traversing even an empty scope.
Use `operation: schema` to inspect topology roots and declared fields.

* `Columns:` accepts declared paths, expressions and `AS name` aliases, with
  commas separating expressions outside quotes and parentheses. Simple legacy
  whitespace-separated paths remain accepted. Aliases can be referenced by
  Filter, Stats, StatsGroupBy and OrderBy.
* `Filter: expression operator value`; multiple uncombined filters are ANDed.
  `And: N`, `Or: N`, and `Negate:` use stack semantics. Missing values use
  three-valued logic and are recorded in `coverage.unknown_filters`.
* String `=~`/`!=~` mean equality/inequality ignoring case; `~`/`!~` mean regex
  match/nonmatch; `~~`/`!~~` mean regex match/nonmatch ignoring case.
  `contains` and `icontains` explicitly search substrings.
* Scalar comparisons: `=`, `!=`, `<`, `<=`, `>`, `>=`; negated inequalities
  `!<`, `!<=`, `!>`, `!>=` are accepted. Operands are typed by the declared
  field. String identifiers such as `1.10`, `001`, `true` and `null` remain
  strings. Numeric and boolean operands must have compatible types.
* Integer regex-family operators follow native bitmask semantics: `~` tests
  whether all operand bits are set, `=~` whether all field bits are contained
  in the operand, `~~` whether any bit intersects. Their `!` forms negate them.
* Lists support native `>=` exact membership and `<` its complement; `<=`
  membership ignoring case and `>` its complement; `= ` / `!= ` with an empty
  operand test emptiness. Regex tests elements. Arbitrary record/map comparison
  is rejected: traverse a record or use a collection function.
* `exists`/`!exists` have no operand. `in_cidr`/`!in_cidr` support IPv4 and IPv6,
  including addresses with a prefix. An invalid address is unknown; an invalid
  network is a query error.
* `Stats: count`, `count <expression>`, `count_distinct <expression>`, `sum`,
  `min`, `max`, `avg`, `std`, `suminv`, `avginv` accept optional aliases.
  `std` is population standard deviation; `suminv` sums reciprocals and
  `avginv` averages reciprocals. Zero reciprocal operands yield null.
  Missing numeric evidence yields null; count/count_distinct yield zero.
* `Stats: platform = linux AS linux_hosts` is a conditional counter.
  `StatsAnd: N`, `StatsOr: N` and `StatsNegate:` combine conditional counters;
  the first counter's label is retained. Numeric aggregates cannot participate.
* With Stats, Columns are grouping expressions. `StatsGroupBy` remains an
  extension; if both are supplied they must agree. OrderBy sorts aggregate
  output labels after aggregation. Without Stats it sorts input expressions.
  Unknown sort values are last in either direction.
* Local `Limit: N` limits the final output after complete aggregation and
  sorting, with `selection_limited` if rows were discarded. **Native Livestatus
  Limit can bound input processing and must not be used for complete totals.**

Arithmetic supports `+ - * / %`, unary signs and `len`. Division/modulo by zero
yield null. `perf(perf_data, "label")` accepts retained raw Nagios perfdata or a
metric mapping. Decimal values are preserved as `{"decimal": "exact-value"}`.

## Parents and child collections

`key` retains the current map key or list index; `value` addresses the current
record when it has no real value field. `host` keeps the enclosing host.
`parent`, repeated `parent.parent`, and typed ancestor names such as `interface`
allow selecting enclosing records and keys without another query. Actual
`host`, `key`, and `value` fields in retained rows keep their ordinary meanings.

Collection functions take a local collection path and one quoted child filter:

```text
GET hosts
Columns: name, hardware.memory.installed_bytes AS ram, count_where(hardware.disks, "type ~~ nvme") AS nvme, sum_where(hardware.disks, "type ~~ nvme", "size_bytes") AS nvme_bytes
Filter: any_where(hardware.gpus, "pci_address exists") = true
OrderBy: name
```

`any_where` and `all_where` return booleans; `count_where` counts matching
children; `sum_where` sums a numeric expression in matching children. Empty
known collections return false/true/0/0 respectively. Missing collections
return null. Unknown child predicates propagate unless a decisive any/all
outcome exists. Thus GPU hosts with zero known NVMe disks remain in the result.
The child filter is one condition; nested functions can express further child
conditions. It is not a multiline LQL program.

```text
GET hosts.hardware.disks
Columns: model
Stats: count AS devices
Stats: count_distinct host.name AS hosts
OrderBy: devices desc
```

## Retained joins and set operations

The tool argument wrapper is `request`. The following joins a complete host
selection to a complete service selection. Names can be matched directly in
the current Checkmk-only installation; services require host plus description
when correlating service records.

```json
{
  "request": {
    "operation": "result",
    "result_ref": "<host-result-ref>",
    "combine": {
      "result_ref": "<service-result-ref>",
      "how": "left",
      "on": [{"left": "name", "right": "host_name"}]
    },
    "query": "GET result\nColumns: left.name AS host, right.description AS service, right.state AS state\nOrderBy: host, service"
  }
}
```

| `how` | Output |
| --- | --- |
| `inner` | Nested `left`/`right`, every matching pair |
| `left` | Every matching pair and unmatched left rows with right null |
| `anti` | Left rows with known keys without a known right match |
| `intersection` | One left row for each matching key |
| `union` | Exact row deduplication across both inputs; no `on` keys |

`on` can contain multiple scalar path pairs. Null keys never match other null
keys and unknown left keys are excluded from anti results. Unknown right keys
prevent complete absence claims even if an anti row is emitted. Combinations
are materialized before the subsequent GET result selection; excessive join
fanout raises an error rather than retaining a partial result. One combination
per call can be chained through the new result_ref.

## Evidence and configured bounds

Derived results carry `input_provenance`, original observation/generation
metadata and inherited source dependencies. They have source `retained` and
language `result-lql`; they do not invent a new observation timestamp.
Disabled cache/checkmk source switches also apply transitively to derived
results. Incomplete or explicitly limited inputs make `query_complete` false.
Unknown join keys are counted in `coverage.join` and also make completeness
false. Original retained rows are never modified.

`coverage.fields` describes candidate input fields; `coverage.matched_fields`
describes fields in selected rows. Statistics record known/unknown operands.
Read these together with query_complete, selection_limited and
input_selection_limited when interpreting totals or absence.

`agent.topology2_query` in config.yml controls the existing timeout, row,
depth, retention and byte bounds. `max_graph_objects` charges traversal,
expression, schema-inference, join and serialization work. New explicit bounds
are `max_expression_nodes: 256` and `regex_timeout_seconds: 0.05`.
Expressions are memoized per record/context within one query. All inputs are
materialized before execution; expression evaluation performs no source I/O.

## Migration and validation

The old substring meaning of `~` was incorrect for LQL. Rewrite those requests
using `contains`/`icontains`, or supply an intentional regex. Columns with Stats
now group rather than being ignored. Numeric-looking strings no longer require
quotes to preserve identity. Unsupported syntax fails explicitly.

The regression suite covers these changes, collection uncertainty, complete
retained selections beyond previews, one-to-many/composite joins, exact metrics,
source switches, reference isolation and work bounds. Native socket transport
is unchanged and tested with fake wire responses. A production CMC/socket and
paid model calls were not used for this release's validation.
