# Nerdush AI

Version **1.1.74** adds public IP registration and diagnostics for configured
external endpoints through `query_infrastructure`.
See [release 1.1.74](sources/docs/releases/1.1.74.md).

Version **1.1.73** reports the running Git revision after Telegram startup for
TestBridge restart verification. See [release 1.1.73](sources/docs/releases/1.1.73.md).

Version **1.1.72** adds a manual Kubernetes snapshot export while automatic
collection remains disabled. The standalone script explains its plan offline by
default, `--probe` checks limited access and `--collect-once` exports all pages of
the declared safe resource set to a private JSON file. It also expands workload,
Service and Ingress fields and accepts valid empty Kubernetes label values.
See [release 1.1.72](sources/docs/releases/1.1.72.md),
[the cleanup boundary](sources/docs/runtime-cleanup.md) and
[memory ownership and recovery](sources/docs/conversation-segment-memory.md).

Infrastructure inventory is read directly from the resident
**topology2** object. Current monitoring uses **Livestatus through socat**; public
web search uses **Tavily**. DuckDB, its SQL tool and its prompt have been removed.

Every conversational request uses the E0 model/tool loop with ordered provider
fallback. The model interprets scope and blocking ambiguity; grammar matches do
not execute conversational actions. Fixed commands such as `/live_crit` retain
their shared action catalogue and infrastructure service. Role and
style do not select data tools. Model final answers use a structured schema
derived from the shared YAML standard; the renderer presents ordinary prose
naturally. Infrastructure references, columns and requested row delivery are
checked before rendering, with bounded correction of invalid answers.

The existing Ansible inventory pass also reads PCI display controllers with
`lspci -D -nn -vmm`. GPU models, vendors, PCI IDs and revision populate the shared
`hardware.gpus` records with source evidence and capture times. PCI identities
join the existing Checkmk inventory and monitoring bindings. See
[release 1.0.105](sources/docs/releases/1.0.105.md).

## Images in Telegram

Send a photo or JPEG/PNG/WebP image document with an optional caption. Reply to an
image for a specific follow-up; albums are collected into one ordered request.
The existing E0 model reads the image and can consult the usual infrastructure
tools when required. Image observations remain user-supplied evidence.

Configure `telegram.images` and model-profile `supports_images` in
`sources/config.yml`. Install the updated requirements (including Pillow) in the
existing runtime before restarting. See [1.1.68 release notes](sources/docs/releases/1.1.68.md)
for retention, archive boundaries and validation details.

## Kubernetes

The registered Kubernetes domain collector reads native objects through a
selected kubeconfig file/context into the existing organization-scoped topology2
graph. Cluster IDs and native object UIDs preserve identity independently of
Host/GCP placement. Complete paginated lists replace their scope; failed scopes
retain prior observations with coverage diagnostics. Status comes from the
published inventory generation. Kubernetes-only polling defaults to 60 seconds
through the existing JobQueue and preserves host inventory and its timestamps.
The full static refresh cadence remains independent.

The supplied collector configuration keeps `topology.collectors.kubernetes: false`.
The prepared `evogene-k8s` selector uses `/opt/nerdush/credentials/kubeconfig`;
an optional context overrides the file's `current-context`. Enable the source
explicitly and restart only after reviewing connection and scope. While enabled,
validated Kubernetes queries with `freshness="live"` acquire
the native domain before execution; failed scopes retain prior observations with
explicit failure evidence. Events, container requests/limits and Pod/PVC mount
associations use the same typed graph. Install the Kubernetes client dependency
in the runtime before enabling collection. Preview the standalone diagnostic with
`python3 sources/scripts/check_kubernetes.py --kubeconfig /opt/nerdush/credentials/kubeconfig`;
add `--probe` only when ready for limited API reads. For a full manual snapshot,
use `--collect-once` with explicit organization/cluster IDs and an output path
outside the checkout. This neither enables automatic collection nor imports
the export into the running bot. See the
[Kubernetes connection and access guide](sources/docs/kubernetes.md) for the
credential mount, organization ownership, namespace scope, read-only RBAC and
current refresh cadence.

## Queries and results

`query_infrastructure(query, parameters, freshness)` now uses a documented
read-only **Cypher** subset: MATCH, OPTIONAL MATCH, WHERE, UNWIND, WITH, RETURN,
aggregates, ORDER BY, explicit SKIP/LIMIT, UNION and correlated read subqueries.
It executes on resident records without Neo4j or a new dependency. Native
Livestatus LQL remains internal source transport.

The tool publishes the complete generated type/field/enum/relationship catalogue,
including all SourcePatch contributions, plus examples and discovery procedures.
`CALL topology.schema('Host')` describes a type; `CALL infrastructure.schema('services')`
discovers provider fields. Explicit CALLs acquire collector data and monitoring
problems or load complete retained selections for local joins/calculations.

`MATCH (h:Host)` always selects registered resident assets. MonitoringTarget and
source collection hosts are separate populations, independently of freshness.
Alphabetical classification uses declared machine_type, device_type and
checkmk_address fields. Label/equality/IN indexes are reused; all computations
preserve null uncertainty and original per-cell source evidence.
See [the Cypher reference](sources/docs/cypher.md) and
[release 1.0.97](sources/docs/releases/1.0.97.md) and
[release 1.0.99](sources/docs/releases/1.0.99.md).

Completed execution and inventory coverage are assessed independently. Schema
annotations distinguish missing cells from undetermined enum classifications.
The renderer supplies concise coverage/freshness notices from retained data;
model preview limitations are not user-facing delivery warnings. Classification
values are translated for display without modifying source rows. Different
projections have independent column layouts. Typed nested records use configurable
overview fields; an explicit all-fields request preserves the full selected data.
Grouping requests retain all selected combinations, with original inventory
coverage and observation age kept separate from delivery.
Owner overviews can declare grouping keys and aggregates over complete retained
component records. The runtime executes this view through Cypher, counts groups
separately from original records, and keeps the original records in Details.
For example, a GPU overview by host shows host, device count and known models;
PCI identifiers are available in Details. Explicit individual-device requests
keep individual rows.

Complete selections are retained by request-scoped `result_ref`; model preview
limits do not reduce the displayed selection. Telegram monitoring output uses
compact blockquotes: state circle, host, age and service/details. Both scalar-column
and single typed-record projections (`RETURN row`, including aliases) use this layout.
Paging waits for an explicit continuation in page mode and uses retained rows
without another model/source call. Tables and inventories default to the first 10 rows with
Next / All buttons when rows remain. All displayed tables share the requested
row budget. Asking for all entities keeps this initial page; explicitly asking
for all rows or the entire table authorizes complete delivery in cancellable
batches. Delivery policy and automatic continuation are configured under
`telegram.delivery` in `sources/config.yml`; layouts and translations stay in
`YAML/presentation/telegram.yml`.
Compact inventories remain tables when their meaningful columns fit the configured
width. Empty columns move to an explicit unavailable-fields notice and Details;
shared namespace/path prefixes may move above the grid without losing full
identifiers. These choices use the complete retained selection before paging and
are configured under `telegram.delivery`.

## Configuration and deployment

The single configuration is `sources/config.yml`.
`logging.llm.verbosity` selects summary, bounded content or full prompt diagnostics;
full mode records messages, bound tool/response schemas and assembly provenance
without text truncation. See [prompt logging](sources/docs/prompt-logging.md). Tool result reuse is configured
under `agent.tool_cache`: a global switch and per-tool `enabled` / `ttl_seconds`
overrides. `query_infrastructure` has a 30-second TTL within one bot request;
complete retained evidence survives expiry. See [cache configuration](sources/docs/cypher.md#tool-result-cache). Application YAML catalogues
are under `sources/YAML/`; Git, GitHub, `container-files` and
`sources/routing/nlp/` stay in place. NLP compilation artifacts share
`/opt/nerdush/nlp/compiled/`. Static
`topology.collectors` currently enables `check_mk` and `ansible_facts`.
`netconf`, `snmp`, `ssh`, `pfsense_config` and `kubernetes` can be enabled
independently. All collectors are declared in `YAML/enrichment.yml` and run through
shared adapters; Kubernetes uses the domain phase rather than host inventory.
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

- [Three-tier context management (L1/L2/L3)](other/Three-tier-context-management.md)
- [Runtime architecture](sources/docs/architecture.md)
- [Release 1.0.83](sources/docs/releases/1.0.83.md)
- [Collector declarations and source graph](sources/docs/topology-sources.md)
- [Kubernetes connection and access](sources/docs/kubernetes.md)
- [Topology declaration](sources/YAML/README.md)
- [Prompt layers](sources/prompts/README.md)
