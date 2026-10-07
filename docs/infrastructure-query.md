# Infrastructure query contract (extended LQL)

The model has one infrastructure data tool, `query_infrastructure(query: string)`,
and, when configured, `search_web`. The model does not choose a collector. The
runtime tries installed, enabled collectors in the order set by
`agent.context_broker.evidence_source_priority` in `config.yml`. The `redis`
priority tier selects the resident `cache` adapter. The current adapters are
the resident topology graph and the Checkmk Livestatus socket; other listed
tiers are reserved until a collector adapter is registered.

## Requests

Exactly one read-only request is accepted per call. Lines after `GET` are LQL
headers. Header spelling is significant. A query cannot execute arbitrary
commands or write to a source.

```text
GET hosts
Columns: name AS host, hardware.memory.usable_bytes AS ram
Filter: name = srv01
OrderBy: name
Freshness: auto
```

`Freshness: auto` is the default and follows source priority. `snapshot` uses
the resident graph, and `live` uses Livestatus. Resident graph collections
include nested paths such as `hosts.network.interfaces`. Flat Livestatus
tables can be addressed with native LQL; `GET columns` discovers their fields.
The normal `Columns`, `Filter`, `And`, `Or`, `Negate`, `Stats`, `StatsAnd`,
`StatsOr`, `StatsNegate`, `StatsGroupBy`, `OrderBy`, and `Limit` headers are
handled by the applicable executor. For a host request combining resident
hardware with Livestatus host fields, the runtime fetches source projections,
joins unambiguous host names, and evaluates the requested projection, filter,
and calculation on the retained combined result.

Other request forms:

```text
GET schema
```

```text
GET problems
Severity: critical
Actionable: true
Host: srv01
```

```text
GET result
ResultRef: topology2:...
Columns: host, ram
Filter: ram > 0
OrderBy: ram desc
```

`GET problems` reads current host and service monitoring problems, including
hosts not present in the resident graph. `GET result` applies local LQL to
the complete retained selection, without fetching another collector. Result
references are scoped to the current request and expire after it finishes.

## Response

Every response uses `nerdush-infrastructure-query/v1` and reports `issues`,
`source_attempts`, `availability` (`present`, `absent`, or `unknown`), and
`query_complete`. Data responses additionally provide bounded preview `rows`,
the full `row_count` or `total_rows`, `observations` (source, time and per-cell
lineage), and a `result_ref` for rendering or a local follow-up. The retained
selection contains all rows, even when the model sees a page-sized preview.

An empty response is `absent` only if all eligible sources were checked and
completed. A failed, disabled, or partial source leaves absence `unknown`;
the original source error is preserved in `issues`. Successful rows may be
`present` while the selection remains incomplete. When two sources report the
same uniquely named host, non-null values from the earlier source take
priority; a later source fills missing cells and its provenance follows those
cells. Duplicate names within one source are not silently joined.
