# Nerdush AI

Version **1.0.87** reads infrastructure inventory directly from the resident
**topology2** object. Current monitoring uses **Livestatus through socat**; public
web search uses **Tavily**. DuckDB, its SQL tool and its prompt have been removed.

The existing NLP action IDs execute through these same data sources. Unmatched
requests use the semantic intent cache and optional classifier, then one primary
model/tool loop with ordered provider fallback. Role and style do not select data
tools. The primary model can correct routing with `request_tools` inside the same
turn; ordinary conversation makes no data call and needs no JSON envelope.

## Queries and results

`query_topology` supports a small LQL-style language over declared Snapshot paths:
GET, Columns, Filter, And/Or/Negate, OrderBy, explicit Limit, Stats and StatsGroupBy.
It traverses nested objects directly and reports nulls, coverage, source failures,
generation and collection time. It does not execute SQL or implement arbitrary
joins. `query_livestatus` accepts native Checkmk LQL for live observations and
metrics. `query_monitoring_problems` performs focused source-filtered problem reads.

Static LQL filters consume schema-declared hardware/model, component, source and
IPv4/IPv6 indexes. Mixed filters keep their indexed selection and evaluate only
unresolved candidates. Indexes rebuild automatically on startup/refresh; an
explicit `repository.rebuild_indexes()` replaces only the index bundle. Query
logs and graph-dump index reports identify the exact build and fields consumed.
See [release 1.0.85](sources/docs/releases/1.0.85.md).

The `query_infrastructure` tool now publishes the complete declared topology type
and field catalogue with the extended LQL instructions. `GET schema hosts` lists
direct fields by source; `GET schema Host` describes the resident Host type.
Source-owned patches and raw observations remain queryable through `hosts.sources`.
See [release 1.0.86](sources/docs/releases/1.0.86.md).

For a list of registered resident hosts, request `GET hosts` with
`Freshness: snapshot`. `Freshness: auto` can also include monitoring-only
Checkmk targets; [release 1.0.87](sources/docs/releases/1.0.87.md) clarifies
that scope and reuses an already sorted result without another tool call.

Complete selections are retained by request-scoped `result_ref`; model preview
limits do not reduce the displayed selection. Telegram monitoring output uses
compact blockquotes: state circle, host, age and service/details. Paging waits for
an explicit continuation and uses retained rows without another model/source call.
Other inventory tables keep their existing formatting.

## Configuration and deployment

The single configuration is `sources/config.yml`. Application YAML catalogues
are under `sources/YAML/`; Git, GitHub, `container-files` and
`sources/routing/nlp/` stay in place. NLP compilation artifacts share
`/opt/nerdush/nlp/compiled/`. Static
`topology.collectors` currently enables `check_mk` and `ansible_facts`.
`netconf`, `snmp`, `ssh` and `pfsense_config` can be enabled independently. All
collectors are declared in `YAML/enrichment.yml` and run through shared adapters.
Each host retains source-owned `sources` contributions and `resolution`
provenance alongside its canonical branches. Live remains a virtual graph view:
every access reads Livestatus again, without storing values in inventory dumps.
Asset identities remain in
memory and are recomputed from current sources after a restart. Graph classes
are generated from `sources/YAML/schema.yml`; asset collisions receive random
salt so distinct hosts are retained under unique keys.

Tavily requires
`TAVILY_API_KEY`, `web_search.enabled` and the web source switch. Its HTTP client
is created only for a search. The shipped configuration removes database ingestion
and Live-table refresh settings; static topology refresh remains configurable.

Use the existing restart-only deployment script. Code remains bind-mounted;
there is no image build, entrypoint change or automatic deployment. Existing Redis
sessions, semantic cache, checkpoints and persistence remain.

## Documentation

- [Runtime architecture](sources/docs/architecture.md)
- [Release 1.0.83](sources/docs/releases/1.0.83.md)
- [Collector declarations and source graph](sources/docs/topology-sources.md)
- [Topology declaration](sources/YAML/README.md)
- [Prompt layers](sources/prompts/README.md)
