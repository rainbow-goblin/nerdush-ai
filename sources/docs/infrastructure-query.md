# Infrastructure query standard (extended LQL)

The model-visible data tools are `query_infrastructure(query: string)` and optional
`search_web`. Deterministic NLP actions and `/live_crit` use the same infrastructure service. The
model requests logical data and operations; the service determines which sources
can satisfy them. Presentation consumes ready result references.

`agent.context_broker.evidence_source_priority` in `config.yml` orders enabled,
installed adapters. Eligibility also depends on the requested fields, operations
and freshness. Bootstrap registers resident topology and configured Checkmk Livestatus, SSH
and SNMP/NETCONF adapters. The latter reuse installed fixed read-only collectors;
they require explicitly resolved bounded targets. Source capability declarations
are in `YAML/standards/collectors.yml`. Other priority tiers provide no acquisition
capability until an adapter is registered. The legacy `redis` priority tier selects resident acquisition and
retains the original observation provenance.

## Declarations and prompts

`agent.interface_standard_file` selects `YAML/standards/interface.yml`, the shared
exchange standard for requests, observations, query results and final answers.
One declaration supplies field/status choices, schemas, answer normalization and
model guidance. Settings and operational defaults are in `config.yml`.

`agent.e0_contract_file` selects `YAML/prompts/e0_contract.yml`, containing model-facing
query guidance, tool descriptions and runtime prompt templates. The historical
filename is retained; answer forms have moved to the shared standard. The loader
renders explicit prompt text only. Configuration appends a concise answer guide
derived from the standard rather than attaching the full YAML document.

All prompts remain in `sources/YAML/prompts/`. `YAML/presentation/telegram.yml` defines
user-facing wording and layout; `YAML/presentation/answers.yml` supplies field and value
labels. These renderer templates are not included in the model prompt.

## Requests

One read-only request is accepted per call. Lines after `GET` are LQL headers;
header spelling is significant. A request cannot execute arbitrary commands or
write to a source.

`YAML/standards/query.yml` declares accepted headers, repetition rules, extended
directives, collection identity fields and source delegation capabilities. The
configured shared standard supplies status choices. The existing typed LQL
compiler validates paths, aliases, functions and arithmetic before source rows
are evaluated, including when the selection is empty. Source dependencies come
from that compiler, so names inside quoted literals cannot become requested
columns by accident.

```text
GET hosts
Columns: name AS host, hardware.memory.usable_bytes AS ram
Filter: name = srv01
OrderBy: name
Freshness: auto
```

`Freshness: auto` follows eligible configured sources, `snapshot` restricts
acquisition to resident data, and `live` requests an eligible live source.
Freshness requirements and observed freshness remain separate: successful source
execution does not make every returned observation current.

Resident collections include nested paths such as `hosts.network.interfaces`.
Flat Livestatus tables use the same typed selection language. A compatible native
subset can execute directly in Livestatus to avoid downloading aggregate inputs.
`GET schema` discovers the
logical catalogue and supported query operations; `GET schema hosts` or another
collection narrows discovery, while `GET schema Host` selects a declared type.
The entire field catalogue is not appended to every
model invocation.

Simple columns can be separated by whitespace. Commas are needed between
expressions and aliases, for example `Columns: name, hardware.memory.usable_bytes
/ 1024 AS ram_kib`. Aliases can be referenced by subsequent filters and ordering.
`Filter` clauses form a stack: `Or: 2` combines the preceding two predicates;
`And` and `Negate` retain the same ordered stack semantics. `Stats` and its stack
operations use the same compiled predicates. `StatsGroupBy` groups statistics by
declared expressions. All filters, sorting and final `Limit` apply after the
required source populations and fields have been combined.

`key` preserves an original resident collection key. `host.*`, `parent.*` and
declared ancestor aliases retain owning-record context when selecting nested
collections. Source adapters reconstruct projected nested branches instead of
discarding their correlation with an owning host.

Targeted remote acquisition uses the same language, for example:

```text
GET zfs_datasets
Columns: host.name AS host, name, used_bytes, available_bytes
Host: srv01
Freshness: live
```

`GET syslog` reads the declared SSH log collector; `TimeRange: today` uses the
configured infrastructure-query timezone. The collector's event and dataset
bounds remain explicit partial coverage, even when the call itself succeeds.
An unrestricted fleet query does not start an all-hosts SSH scan.
Adapters without a declared historical time-window binding report that gap
rather than silently treating a historical request as a current-state request.

Headers such as `Columns`, `Filter`, `And`, `Or`, `Negate`, `Stats`, `StatsAnd`,
`StatsOr`, `StatsNegate`, `StatsGroupBy`, `OrderBy` and `Limit` are handled by the
applicable executor. Aggregate and limit pushdown must preserve the logical query
meaning when sources overlap or contribute different fields. A mixed host request
can combine resident and monitoring observations, then evaluate the final
projection, predicates and calculations over the retained combined selection.

Focused monitoring:

```text
GET problems
Severity: critical
Actionable: true
Host: srv01
```

`GET problems` reads current host and service problems, including monitoring-only
objects. General problems include WARN, CRIT and UNKNOWN. Severity and actionable
filters narrow the selection only when requested.

Retained transformations:

```text
GET result
ResultRef: topology2:...
Columns: host, ram
Filter: ram > 0
OrderBy: ram desc
```

`GET result` operates on complete retained data without recollecting sources. It
creates a new ready reference for the transformed result. References are scoped
to the current execution; earlier final selections are exposed through the
runtime's historical selection catalogue rather than arbitrary old references.
All calculations, grouping, sorting, limits and combining selections belong to
this tool, before the final answer is prepared.

Saved selections can also be combined in the same request:

```text
GET result
ResultRef: topology2:left
Combine: inner topology2:right
On: name=host_name, service=description
Columns: left.name AS host, right.state AS state
```

`Combine` accepts `union`, `intersection`, `inner`, `left` or `anti`, followed by a
saved reference. Joins use one or more comma-separated scalar field pairs in
`On`; missing keys never match each other. `union` deduplicates whole rows and
does not accept `On`. Inner and left joins expose `left.*` and `right.*` fields;
the resulting selection receives its own ready reference and original lineage.

## Result standard

The model receives independent status axes:

| Field | Meaning |
|---|---|
| `execution_status` | Execution completed, completed partially, or failed |
| `coverage` | Coverage of requested objects, fields and predicates; verified scope and named gaps |
| `freshness` | Whether observations are fresh, stale, mixed or unknown |
| `preview` | Whether model-visible rows contain the whole retained selection or a bounded preview |
| `observations` | Original source, observation time, object/field identity, value availability and lineage |
| `source_attempts`, `issues` | Sources attempted, concrete outcomes, failures, ambiguity and contradictions |
| `result_ref` | Complete retained data available for another tool operation or final rendering |

An empty selection means no matches in the verified scope. It supports an absence
claim only when object, field and predicate coverage are sufficient; failed or
unsupported sources leave an explicit gap. Successful rows can coexist with
incomplete coverage. Preview truncation is a delivery bound, not lost acquisition
coverage.

Memory and Redis are storage locations, not original observation sources. Reading
a stored Checkmk value preserves its source and observation time. Higher priority
suitable values take precedence; later sources fill missing fields, with
per-value provenance. Identity ambiguity and contradictory observations remain
visible instead of producing an arbitrary silent merge.

## Model delivery bounds

Infrastructure results use the JSON wire encoding declared in
`YAML/standards/interface.yml.model_delivery`; the generic compact-table preference
cannot change declared arrays into positional table objects. The same result
standard applies when a runtime budget prevents a call or a tool operation
fails. A source that was never attempted has unknown availability and coverage.
Original execution error messages are retained.

When the remaining model input budget cannot hold a tool result, runtime reduces
only the model preview and optional metadata. It preserves the result reference,
execution and coverage status, freshness, and bounded observation origins.
Delivery diagnostics identify that reduction. The full result remains available
for presentation or another scoped `GET result` operation; acquisition status
and coverage are not recalculated from the shortened preview. No additional
legacy evidence-reading tool is required.

## Final answers

All final model answers use the shared AnswerDraft structure. Ordinary dialogue
can contain only readable paragraphs or code blocks. Infrastructure reports add
exact ready `presentation.result_refs`, selected field labels and supported
presentation choices. `content.facts` binds numerical statements to tool-computed
values. Useful gaps belong in `content.caveats`.

Runtime first normalizes the answer, then calls the infrastructure service's
finalization step. Compatible legacy `presentation.query` values containing
`GET result` with one selected reference execute through that service and record
a migration diagnostic. Other legacy query declarations remain diagnostics and
do not grant an execution capability. A comparison presentation by itself does
not combine selections.

The renderer reads full ready results, resolves bound scalar paths, and formats
units, labels and layout. Telegram delivery owns paging. Neither layer issues
infrastructure requests, selects data with LQL filters or combines selections.
Missing references, scalar paths or unsupported display conversions preserve
healthy content and add specific YAML-owned gaps. Partial monitoring reports
preserve both successful rows and the original source errors. Plain provider
fallback answers are normalized into AnswerDraft without rejecting useful prose.

See [responsibilities.md](responsibilities.md) for ownership boundaries and prompt
composition.
