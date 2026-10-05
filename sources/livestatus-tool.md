# Direct Livestatus / LQL tool

`query_livestatus` accepts one multiline `query` string containing a Checkmk LQL
`GET` request. It is available directly to the executor alongside
`query_topology2` and `query_monitoring_problems`. It does not collect or hydrate
the topology graph before executing the query.

```json
{"query":"GET services\nColumns: host_name\nFilter: has_been_checked = 1\nStats: state = 0\nStats: state = 1\nStats: state = 2\nStats: state = 3"}
```

The actual core defines table/column availability. For a specific uncertainty,
query `GET columns` with `Columns: table name type description` and filters on
`table` and/or `name`. The full model-facing language guide lives in
`prompts/livestatus.yml` and includes filter stacks, list/dictionary operators,
Stats/grouping, metric filtering/sorting, history, RRD data and wait semantics.

The transport uses the existing `checkmk.livestatus_socket` and socat. It replaces
protocol headers with JSON, fixed16 framing, column headers and KeepAlive off.
It rejects commands, embedded requests and control characters; it leaves table,
field and expression validation to the monitoring core. Core errors include
their status and a bounded diagnostic. Direct calls obey the Checkmk source
switch, model call budget, evidence ledger and configured tool logging. There
is no status cache or automatic retry.

Successful answers use the same named-row / `result_ref` presentation lifecycle
as topology2. The renderer can display every retained row although the model
preview is shorter. Identifiers and numeric values are preserved: a host is
`hosts.name`, a service is `(services.host_name, services.description)`.
Aggregate `stats_N` columns correspond to the ordered Stats expressions in the
returned `query.stats`. Output row counts are distinct from aggregate measures.

No `Limit` is injected. An explicit Limit can restrict Stats input, so aggregate
coverage is marked limited. A plain list filling its Limit is also marked limited
because further matches may exist. Coverage is emitted by the renderer even if
the model omits it. Response/retention overflow returns an error; it never returns
a silently truncated selection.

All direct-tool settings are in `agent.livestatus_query` in `config.yml`: enabled
flag, guide path, socat executable, core and total deadlines, socat guards,
concurrency and byte limits. Full-result row/byte limits, preview size and
retention lifecycle reuse `agent.topology2_query`. The total deadline includes
queue time; timeout/cancellation kills and reaps the socat child. These limits
apply independently to the direct reader and the graph's existing collectors.

The release adds no dependencies or deployment steps. It uses the existing
mounted sources/configuration and socat/socket access. Operators can disable the
tool with `agent.livestatus_query.enabled: false`.

Validation covers real subprocess pipes with simulated core frames, Unicode,
diagnostics, framing and byte limits, timeout/cancellation, read-only boundaries,
source/call policies, retained-result rendering and the actual LangChain executor
loop. Installed table/column support and performance on the evo site require
runtime verification; no live evo endpoint was available during development.
