# Topology2 normalization

Topology2 owns its runtime code in `nerdush/topology2/` and its declarative standard
in `YAML/`. The latter is a specification directory, not another resident
graph: `schema.yml` defines types and meanings, while `queries.yml` defines collection
bindings. `YAML/prompts/e0_contract.yml` defines the active Cypher tool contract;
`YAML/prompts/topology.yml` remains a compatibility description for the old tool.
Cross-domain response rules belong in YAML prompts/configuration; Python
contains generic execution and rendering algorithms, not hardware- or device-specific
answer templates.

## Partial field display review

`presentation/field-preferences.yml` holds only operator-reviewed `Kind.field`
annotations. `prompts/answer.yml` includes this catalogue for every execution
level and persona. Python serializes the annotations into the shared prompt and
its component trace; it does not filter queries, rewrite columns or judge which
facts answer a question. The YAML prose defines each display mode.

Add only attributes actually reviewed: `display`, `importance`, a positive
integer `priority`, or a `comment`. Unlisted fields and missing/blank attributes
remain undecided. Editing one entry does not set a default for neighboring or
nested fields. Explicit user requests remain authoritative, including requests
for fields normally marked `do_not_offer`.

Declared `alias_of` fields may be consolidated in a future review catalogue, but
different explicit annotations remain separate until that review. Equal values
alone do not establish equivalence: source observations and physical/logical
interface measurements retain their owners and provenance.

The graph does not read the legacy topology. Hardware anchors, classifications
and measurements remain resident source observations. Static enrichment reuses
the legacy bounded transport and inventory helpers. Collectors choose observations
and assemble branches; the common `normalize()` function interprets schema rules.

## Current runtime: 1.0.93

Collector declarations use enrichment version 2; schema version 15 and dump
format 8 expose `hosts.<asset>.sources.<collector>` and `resolution`. See
[source graph and adapter procedure](../docs/topology-sources.md) and
[release 1.0.82](../docs/releases/1.0.82.md). Canonical inventory paths and virtual
Live reads retain their existing behavior.

Release [1.0.83](../docs/releases/1.0.83.md) checks schema applicability before
registration extraction and remote normalization, rechecks retained observations
when the platform becomes known, and seals exclusions as `not_applicable`
coverage without missing-field issues. Canonical quality messages and source
coverage/preservation messages are reported separately.

Release [1.0.84](../docs/releases/1.0.84.md) normalizes Linux/FreeBSD setup facts,
SMBIOS UUID encoding and BIOS calendar dates. Release
[1.0.85](../docs/releases/1.0.85.md) expands hardware/source indexes and makes
mixed filters and IPv4/IPv6 network selection consume them. Release
[1.0.86](../docs/releases/1.0.86.md) publishes the complete generated topology
catalogue and extended LQL instructions to the model, and reports schema lookup
failures per source. Release
[1.0.87](../docs/releases/1.0.87.md) guides resident host queries to the
snapshot population and avoids redundant result transformations.
Release [1.0.88](../docs/releases/1.0.88.md) replaces the model-facing extended
LQL interface with read-only [Cypher](../docs/cypher.md), publishes all types,
fields, patches and relationship paths in the tool description, and preserves
full saved selections and per-cell source evidence. Release
[1.0.89](../docs/releases/1.0.89.md) adds global and per-tool cache configuration
in `config.yml` (`agent.tool_cache`), with a 30-second infrastructure TTL and
independent retention of each acquired result. Release
[1.0.90](../docs/releases/1.0.90.md) adds configurable full prompt logging and
records the loaded/rendered YAML layers and selected persona components without
changing their instructions. See [prompt diagnostics](../docs/prompt-logging.md).
Release [1.0.91](../docs/releases/1.0.91.md) derives the model final-answer schema
from `standards/interface.yml`, checks selected references and requested rows,
and completes Telegram delivery in cancellable batches. Active query examples
belong to the infrastructure tool description; final-answer instructions belong
to `prompts/answer.yml`. The full role/style catalogue is optional in model calls.
Release [1.0.92](../docs/releases/1.0.92.md) declares enum uncertainty in the
schema, keeps completed query execution independent of coverage gaps, and
reserves `AnswerContent.caveats` for runtime notices. Compact coverage notices
and classification translations live in the presentation catalogues;
`table_rendering.coverage_detail: full` restores detailed coverage diagnostics.

Release [1.0.93](../docs/releases/1.0.93.md) supports heterogeneous projections with
shared preferred columns and exact `Presentation.result_columns`/`result_titles`
keyed by selected references (key/value entries in the model transport). Scalar
facts accept a projected alias only for singleton results. `presentation/answers.yml`
configures `record_overviews` for any declared type: field paths (including a collection entry's virtual `key`), translated labels,
optional byte units and retained collection counts. These projections are checked
against the canonical schema at startup; source rows and metadata are unchanged.
Since 1.1.05, the model interprets presentation instructions in context; request
regexes no longer force rows, details, columns or full delivery. Final validation
checks scoped references and existing fields, not inferred meaning or prose
numbers. Semantic guidance belongs in `prompts/e0.yml`, `prompts/interpret.yml`
and `prompts/answer.yml`. No request-specific Python answer template is used.

Delivery behaviour is configured in `config.yml` under `telegram.delivery`,
including the default table mode, continuation across batches and message limits.
The default `page` displays `telegram.reply_table_page_rows` rows with Next / All
buttons while retaining the complete selection. Appearance catalogues contain
localized labels and layouts, not delivery defaults or limits.
The same operator default is exposed in the shared answer schema; explicit
model delivery declarations are preserved. Row visibility follows
`Presentation.include_rows`; scalar facts do not implicitly add record tables.

The resident topology object supplies inventory to `query_infrastructure` using
`MATCH`, `WHERE`, `WITH`, `RETURN` and explicit source `CALL` procedures.
The private acquisition compiler retains GET/Columns/Filter framing for adapters;
native Livestatus remains the monitoring transport. See [responsibilities](../docs/responsibilities.md),
[the query standard](../docs/infrastructure-query.md) and
[release 1.0.77](../docs/releases/1.0.77.md).

## Classes generated from schema.yml

`nerdush.topology2.class_factory.ClassFactory` compiles every record from the
schema once, before collecting sources. `records.py` exports these generated
names; it contains no field declarations. `Snapshot`, `Run`, nested inventory
records, selector diagnostics and Live shapes use the same factory. Adding a new
nested kind/field requires only its schema definition and an observation producer;
there is no Python class list or branch-to-class registry to update.

The factory resolves scalar, enum, map and list types, including recursive
`Dataset.filesystems`. Lists in immutable records become tuples; maps and root
containers are allocated separately for each object. `python_name` provides safe
attribute aliases such as `Controller.class -> cls`. `default`, `construct` and
`constructor_required` declare initial values, eager nested containers and
constructor requirements. `mutable_list` retains mutable diagnostic lists, and
`pair_keys` preserves `(asset,function)` run keys.

Each kind's optional `construction` policy declares mutability, keyword-only
construction and an allow-listed behavior. Behaviors implement operations and
request-time Live reads; YAML cannot select Python imports or expressions.
`Snapshot.runtime_fields` declares internal source/index state separately from
queryable fields. Nested writes resolve their owner/type through this same schema
and replace frozen parent records while preserving their other observations.

Every process starts with no graph state. Startup collects enabled sources,
constructs a fresh nested graph, validates asset keys and rebuilds indexes before
publication. No graph, asset list or salt is restored from Redis/files. In-process
refresh can reconcile its current resident observations; shutdown/restart ends
that lifetime.

Equal UUID/serial/MAC evidence no longer causes the second host to be skipped.
Registration checks the calculated asset against the new graph; a collision adds
cryptographically random salt and rehashes, retrying if necessary. Both hosts and
their observations remain; shared evidence indexes retain all candidate assets.
Only a colliding key is salted. Asset IDs need not match between restarts.

## Shared equipment classification and process-local identity

`schema.yml.normalization.classifications` owns common interface and disk-layer
rules; source profiles reference these rules. The earlier Checkmk
interface rule order remains authoritative. `host_classification` preserves
previous platform, machine and device classification rules as YAML data.
Insufficient Ansible/SNMP evidence produces `unknown`; known lower-priority or
previous classifications may fill this gap. Logical name rules precede generic
Ethernet/PCI evidence. Final network and hardware views share one decision,
while removed source items are not recreated from the previous generation.

Disk records remain in `hardware.disks`. The optional `kind` distinguishes
physical, virtual, loop, mapper, RAID, volume and optical layers. `type` still
means medium/technology; it is not replaced. Capacity queries must select the
wanted layer and host scope explicitly; summing every disk includes overlapping
logical capacity and may include guest-presented storage.

Assets are technical unique keys derived from current UUID, serial or physical
MAC evidence. There is no Redis identity checkpoint, restore or dump importer.
A refresh may reconcile anchors with the current in-memory generation; a restart
recomputes them from source evidence. All derived indexes are rebuilt from the
completed graph, so an old dump and its exact asset values need not be preserved.

`config.yml.topology.collectors` provides independent `check_mk`, `ansible_facts`,
`netconf`, `snmp`, `ssh` and `pfsense_config` switches, with additional switches
validated against the loaded source declarations. The shipped configuration enables only `check_mk`.
With all remote collectors disabled, no enrichment inventory or remote probes
are prepared. Enabled remote collectors use `topology.enrichment` policy and
`YAML/enrichment.yml`; disabled sources and their discovery probes do not run.
The Checkmk switch controls static collection, separately from request-time Live
monitoring and fixed diagnostic tools.

Quality coverage is recalculated after source reconciliation, LLDP and component
projection. Acquisition failures and incomplete walks stay visible separately.
Equal MAC text with different case and RAM at its declared source resolution
do not create false conflicts; genuinely different values remain conflicts.

## Automatic index rebuild and indexed reads

`schema.yml.indexing` declares collection scopes, composite fields and host
reference rules. Scalar, presence, numeric range, scalar-list membership and
collection cardinality indexes derive from the same canonical kind forms.
Scope prefixes and enclosing-owner relations support `host`, `parent` and typed
ancestor filters. No separate copy of record declarations is maintained in code.

Startup and refresh call `nerdush.topology2.merge.reindex(snapshot, declaration)`
once, after reconciliation, classification, LLDP, component projection and final
quality diagnostics. Removed hosts/components and changed assets cannot leave
stale postings. Indexes are derived resident data, outside the serialized graph
and are never persisted as asset identities in Redis.

To rebuild the published graph's indexes without recollecting sources:

```python
resident = await repository.rebuild_indexes()
```

This method uses the same repository lock as refresh, builds indexes on a private
snapshot shell in a worker thread and publishes it after success. Current
callers retain their previous snapshot/index bundle. Failure or cancellation
keeps the previous publication. Generation, collection time and connection
inventory stay attached to the same graph. A standalone process cannot replace
another process's resident indexes; call this method in the running application.

LQL consumes the indexes for equality, casefold equality, numeric ranges,
scalar-list membership, existence, cardinality and Boolean combinations.
Substring/regex filters search distinct indexed values and combine their
postings; they do not invoke the predicate for each graph record. `in_cidr` and
`!in_cidr` use sorted IPv4/IPv6 integer ranges, retaining unknown results for
malformed/absent addresses and the existing scoped-IPv6 semantics. Composite
keys are used even when optional fields are absent; presence/equality postings
preserve unknown outcomes instead of treating missing tuples as false.

Mixed plans evaluate indexed conjuncts first and residual expressions only on
still-possible rows. OR evaluates residuals only where another operand has not
already established true; NOT retains unknown outcomes. Simple column coverage
uses presence postings rather than evaluating every record. Aggregation and
ordering operate on matching records; unindexed scopes retain ordinary traversal. Results,
coverage, provenance and framing keep their existing standard. Host references
use direct case-insensitive lookup; IPv4 extraction uses reverse asset postings.
Compiled reference patterns are reused for NLP spans.

Hardware scopes include system/chassis/board/BIOS/CPU, DIMMs/flash, disks,
ports/transceivers, GPUs and sensor descriptors. All declared static fields have
typed postings: model, vendor/manufacturer, family, form factor, architecture,
device type, capacities, serial and WWN where those fields exist. Compound keys
cover vendor/model, architecture/model, DIMM type/capacity, disk type/bus and port
kind/speed. Separate source-patch scopes permit the same inspection per collector
without counting source objects as canonical inventory.

`runs.json.indexes` reports build ID/time, scope/field/composite counts, field and
composite names, and IP-index fields. Canonical, source and resolution diagnostic
scopes are reported separately. INFO tool-query logs report the same build ID,
access mode, scope size, residual candidate rows, predicate evaluations and
consumed fields. `indexed_filter` has zero row predicate evaluations;
`indexed_filter_residual` identifies the remaining expression work. Counts and
field names never serialize indexed values. See release 1.0.85 for read-only
differential checks on the supplied dump.

Explicit rebuilding validates asset/map-key consistency before construction and
publishes only after all scope, identity, reverse-IP and reference-pattern work
completes. Cancellation signals the worker to stop cooperatively; failure or
cancellation leaves the old bundle and its pinned callers intact. Rebuild changes
the index build ID, not the graph generation, collection time, asset IDs or
connection inventory. Deleted hosts/components and removed source patches are
absent from every new index.

## Complete source preservation

From 1.0.77, source capture retains every supported source object and value
without object-count, field-count, nesting-depth or string-length quotas.
From 1.0.82, captures live in `Host.sources.<collector>.raw`; `Host.extensions`
is a derived read compatibility view. Source and nested-object traversal use explicit stacks rather than Python
recursion. Source types, timestamps, field-name escaping and deterministic order
are retained. Sensitive/unsupported evidence and genuinely partial acquisition
still produce explicit coverage issues according to the YAML standard.

From 1.0.78, raw software inventory is deliberately outside the graph contract.
`inventory_extensions.excluded_source_roots` excludes the entire Checkmk
`software` tree and Ansible software/package roots from capture and retention,
including failed or partial refreshes of older snapshots. These omissions are
not collection errors. Normalized OS, BIOS, storage and network records continue
to use the selected source facts they require. Restart and rebuild the resident
graph to apply the exclusion; archived dumps remain historical evidence.

LQL no longer counts visited objects or aborts after a numeric object quota.
Its shared deadline, expression/regex validation and result framing remain
independent settings. Deep extension requests therefore traverse the full
resident scope while preserving complete input/matched coverage and an explicit
output Limit. Previously discarded source values require a fresh collection;
removing a quota cannot reconstruct them from a partial dump.

## Static enrichment

`enrichment.yml` declares source projections, fixed acquisition requests, access
classification and inventory groups. It references canonical forms and scalar
conversion profiles in `schema.yml`. `config.yml.topology.enrichment` controls
source priority, inclusion of declared unmonitored hosts and bounds.
`config.yml.topology.collectors` controls source switches.
Prompts stay in `YAML/prompts/`; these acquisition declarations are not injected into
the model prompt.

On startup and explicit refresh, the connection candidate list is formed before
hardware registration. Checkmk candidates are joined to the operator's Ansible
baseline by a unique name/address. Disabled and zero-address records are excluded;
ambiguous mappings are reported. Ansible resolves inherited variables and groups.
Bounded existing probes classify access. A private, validated inventory is then
used for declared setup facts, NETCONF RPCs, SNMP, SSH and SCP reads. Only successful graph
construction publishes the final inventory and resident generation. Failed
baseline resolution or inventory validation preserves the previous generation.
Queries retain their generation's immutable inventory while refresh is running.

Sources project to the existing hardware, OS, network and storage branches;
configured priority fills missing fields before each branch's single merge.
Contradictory hardware identities quarantine the competing source. Added UUIDs
do not rename an established MAC-anchored asset. A confirmed replacement cannot
inherit the former machine's observations. Partial/failed sources preserve
earlier values, classification and actual observation times; complete source
collections may remove their own vanished items.

LLDP keeps the existing `host_lldp` binding by local name, index or unique MAC.
No SNMP LLDP local-port number is assumed to be an interface index. Incomplete
neighbor collections retain missing earlier rows and their capture times.
Physical-port and network-interface views share the same bound neighbors.

Source observations and reconciliation diagnostics are stored in host-owned
`sources` and `resolution` records. Old observation/report APIs derive their
views from these records after publication; only connection locators and indexes
remain runtime state. The serialized graph retains its hosts/monitoring_targets/subnets
roots. Query results carry original source times through traversal, calculations
and statistics; dump diagnostics include acquisition and source conflicts.

## Schema applicability and incomplete observations

Before invoking a branch collector, `Declaration.path_applies()` checks each
owner/item kind along the data path against schema-declared platforms. Linux,
FreeBSD, Windows and pfSense can populate `hardware.server`; Junos, Comware and
Supermicro switches populate `hardware.chassis` from explicit system inventory.
There are no duplicate platform lists in the builder. Unknown platforms preserve
observations until classification is available. A branch that is not applicable
is reported normally and does not run its collector or enter merge validation.

Chassis, OS, CPU and BIOS records retain available fields instead of requiring
all identity/descriptive attributes. `require_one_of` prevents empty records;
`complete_fields` describes which absent attributes make a collection partial.
Source fields are validated independently so a damaged field does not discard
valid siblings. An OS system description is not a hardware model, including
pfSense and TrueNAS descriptions; this text is retained in `os.description`.
Expected redirection does not count as a rejected hardware row.

Run states are `ok`, `partial`, `absent`, `not_applicable` and `failed`. Absence
means no observations were available; it preserves previous data and its old
observation timestamp. Inapplicability clears an obsolete branch and its indexes
when classification changes. Failure means invalid observations or a source/
processing error. Canonical writes still reject invalid types, ranges, keys and
enums. Incomplete/error logs include host, asset, branch, state and reason.

Dump format version 3 separates `failures`, `partials`, `absent` and
`not_applicable` lists in runs.json; `by_state` counts all runs. Unfilled branches
exclude those that are not applicable. Schema-required empty collections,
including interface `addresses: {}` and address `dns_names: []`, survive export.
The Telegram dump passes the build declaration to serialization and reporting.

```python
from nerdush.topology2.normalization import normalize

result = normalize(raw_row, "Interface", declaration,
                   source="checkmk.interface", platform="linux")
# result.key: collection key; result.value: fresh canonical mapping
# result.issues: conversion diagnostics, to report as a partial collection
```

The `normalization` section of `schema.yml` declares ordered source aliases,
placeholder rejection, safe key fallbacks, unit conversions, integer ratios,
UUID/date/MAC conversions and platform-aware interface classification. Profiles
project only declared destination fields. Operations are explicitly allow-listed;
there is no expression evaluation. Declaration loading rejects unknown operations,
fields, malformed classification patterns and destination-unit mismatches.

With no source profile, `normalize(value, kind, declaration)` recursively processes
canonical records, maps and lists. Every merge runs this form before schema
validation and uses the resulting payload to construct typed records. Unknown
canonical fields and incorrect types remain visible to validation; strings do not
become integers, and booleans do not become counts or status codes. A failed merge
leaves the previous branch intact. Source conversion failures omit that field and
return diagnostics; collectors retain valid siblings and report gaps. Required,
range, enum and platform checks still run at merge.

Interface names try `name`, `description`, then `alias`; only a valid name is
accepted. A positive integer index supplies `ifN` when none is available. Physical
ports populate `hardware.ports`; all observed interface kinds populate
`network.interfaces`, retaining addresses, MAC and SNMP metadata where valid.
Bond, VLAN, bridge and TAP names are preserved. This classification does not infer
parent/member relationships from shared MAC addresses or Checkmk's bond hint.

The MAC helper was copied into this package and tightened. It checks complete
unicast addresses, rejects zero/multicast values and never pads bytes or coerces
objects to text. `Port.mac` is optional: malformed textual values survive in
`reported_mac` with `issues`, while canonical MACs alone enter identity indexes.
Observed IPv4 and IPv6 addresses are not filtered by the old identity policy.
Addresses, routes and derived subnets support both families; prefix validation
uses the actual address width. Missing enrichment remains missing.

Completed builds log duration and outcome counts; fatal build exceptions log the
traceback and are re-raised. Branch rejection remains separately visible.

## MAC identity fallback

Registration keeps its existing order: valid product UUID, usable serial, then
MAC. The MAC fallback is selected by `identity.select_identity_port()` using the
`identity.mac_anchor` policy in schema.yml. Only usable physical observations
participate; interface classification is rechecked, so a mislabelled VLAN,
bridge, aggregate, or internal Junos interface cannot become identity material.

Junos prefers `fxp0`, `me0`, then `em0` when a valid observed MAC is available.
Logical units and virtual-chassis `vme` are excluded. Management interfaces remain
eligible when down. If none is usable, selection falls back to the first physical
card. A positive inventory/SNMP index determines "first"; missing indexes sort
after valid ones, and natural numeric interface names break ties or serve as the
fallback. Thus nic2 precedes nic10 when indexes are absent. The source row order,
link state and smallest MAC never decide the winner. Inventory index is the
ordering evidence currently available; this does not infer a PCI slot layout.

For MAC-based assets the Host contains `identity_interface` and `identity_mac`,
and registration logs the chosen interface, MAC and inventory index. UUID and
serial assets do not acquire these fields. Correcting the selected MAC changes
the asset hash for affected MAC-based hosts on their next build; UUID/serial
assets remain unchanged. This package has no Redis state to migrate.

## Collection diagnostics

`logging.topology2` in the single config.yml controls this package independently
of the application-wide `logging.level`. The bot applies it at startup; edit
the configuration and restart/redeploy to change it. No hot reload is implied.

```yaml
logging:
  level: INFO
  topology2:
    level: INFO
    components:
      inventory: DEBUG
      collectors: DEBUG
      build: DEBUG
      sources: INFO
      livestatus: INFO
    row_details: true
    accepted_rows: false
    row_values: false
    max_value_chars: 256
```

`level` is the package default; `components` overrides selected module levels.
Available modules are build, collectors, dump, identity, inventory, livestatus, repository,
merge, normalization, schema and sources. Levels are DEBUG, INFO, WARNING, ERROR
and CRITICAL; invalid module names/levels and unknown topology2 options fail
configuration validation. Unlisted modules inherit the package level. Configure
`components: {}` to remove all module overrides. Root handlers accept child
DEBUG records without enabling DEBUG in unrelated application modules.

`row_details` enables DEBUG row decisions in the emitting inventory/collectors
module. Problem decisions are on by default; `accepted_rows` additionally traces
accepted and expected-skipped rows. `row_values` optionally includes only
allow-listed observational fields, bounding each string by `max_value_chars`.
Values default off; field types are still reported. Full inventory, transport
responses, stderr, query filters and arbitrary nested objects are never rendered
by this row preview. These switches do not suppress branch reasons in runs.json.

Each decision reports host, asset (unassigned before identity selection), branch,
source subtree, zero-based row index, object key, outcome, reason code and exact
condition. Memory records distinguish missing attributes and normalization
errors, while keeping partial devices. Repeated labels receive distinct source
keys; physical ports without a MAC are retained.
MAC reasons distinguish zero, broadcast, multicast, malformed format and wrong
source type without requiring raw value previews. Network
decisions distinguish address, prefix, device, route target and gateway errors.
LLDP distinguishes unresolved/ambiguous local interfaces and absent remote
observations. Multiple neighbors on one interface are accepted. LLDP incomplete runs
also receive the same INFO/WARNING branch summary as other collectors.

INFO records each source/query start and completion, row counts, elapsed time,
and transport byte counts, return code and configured timeout. Query events and
their transport/protocol events share a request_id, including concurrent reads.
Transport uses `socat -t 10 -T 60`: the close timeout after EOF is 10 seconds and
the inactivity timeout is 60 seconds. Logs report `socat_close_timeout_s=10` and
`socat_inactivity_timeout_s=60`. The configured total application timeout and
LQL `Timelimit` still apply independently; these socat options do not extend
either deadline. `checkmk.query_timeout_seconds` in `sources/config.yml` is now
10 seconds and controls both deadlines for topology2. No retries are added.

Protocol errors identify the failed stage (header length/format, body length,
status or JSON). They report actual/expected lengths and numeric status where
available, never raw header/body bytes. Stderr is reduced to known OS error
categories; arbitrary stderr, source payloads, filter values and arguments are
not logged or included in transport error messages. DEBUG adds cache activity,
queue wait, accepted frame lengths, host classification/identity decisions and
individual branch outcomes. Existing inventory and schema validation still run.

Collection/build summaries report outcome=ok, degraded or failed. An all_hosts
or all_inventory source failure marks the pass failed; other source failures,
skipped hosts or partial/failed branches mark it degraded. Absent and inapplicable
branches are counted separately and do not by themselves degrade a pass. A failed inventory read,
invalid inventory, absent inventory and absent hardware identity have distinct
skipped-host reasons. This is diagnostic status: existing available monitoring
descriptors are still returned and graph collection behavior is preserved.

## Preserved source observations (1.0.34)

Schema and dump format version 3 add these typed fields without weakening
canonical MAC, address, enum or collection-key validation:

- `os.description` retains OS text reported as `hardware/system.product`;
  explicit model/model_name aliases can still populate `hardware.server.model`.
- `hardware.memory.flash_devices` holds type=Flash devices separately from RAM,
  including source index, locator, manufacturer and part number. `modules` keeps
  incomplete RAM records and their `issues`. A missing locator uses `indexN` or
  the observed row position; it does not fabricate a DIMM slot. Installed RAM is
  summed only when every RAM size/type is present and device identity is not
  ambiguous. Missing form-factor/manufacturer information does not hide a known
  RAM total. Repeated locator/index observations survive separately and prevent
  an unjustified total; explicitly zero-size slots remain empty slots.
- Physical ports and network interfaces expose `name`, `snmp_index`, optional
  canonical `mac`, textual `reported_mac` and conversion `issues`. Unique names
  retain their existing keys. Repeated names use `name/ifN`; repeated/missing
  indexes use row suffixes. Equal names or MACs alone never merge observations.
  NULL0 and Junos esi/gr-/pfh-/pfe- interfaces remain in the network branch with
  kind=virtual instead of being counted as physical hardware ports.
- Routes retain `reported_target`, `reported_gateway`, `reported_type` and source
  row. A source target such as `unreachable` is kept with its corresponding type
  and no fabricated destination. A malformed gateway does not erase an otherwise
  valid route: canonical gateway is omitted, reported text and issues remain.
- `network.interfaces.*.lldp_neighbors` is the authoritative list for physical
  and virtual interfaces. Resolve local references by name, index, or a unique
  canonical MAC; Junos unit indexes can identify physical parent ports. A unique
  physical MAC match takes precedence over logical units sharing that MAC.
  Ambiguous or missing local interfaces retain observations in
  `network.lldp_unresolved` with candidate matches. Remote non-MAC chassis IDs,
  MAC-valued port IDs, complete system names and all management addresses are
  preserved. Physical ports mirror the neighbor list; legacy `lldp_neighbor`
  remains filled only when exactly one neighbor is present. The manifest counts
  authoritative observations once, including those on virtual interfaces.

`rejected` counts discarded rows, not retained observations with field issues.
Such observations may still produce `partial`, with explicit reasons. Missing
inventory and genuinely invalid canonical writes continue to be visible. There
is no blanket conversion of errors to success. Older typed dump fields remain
readable; no Redis state, Checkmk settings or transport limits are changed.

## Metadata and request-time monitoring properties (1.0.35)

Schema/dump format 4 retains all Checkmk groups, labels, parent host names, the
configured alias and the reported monitoring address. `checkmk_group` remains a
compatibility view of the first group; use `checkmk_groups` for membership tests.
Labels are preserved even when classification does not use them. Criticality is
still derived only from an explicitly reported `cmk/criticality` label; an absent
label stays unknown. A parent name is evidence, not a fabricated resolved asset.

Service descriptors and monitoring-target checks retain their display name,
groups, labels, check command, and explicit Checkmk host/description binding.
Collection does not freeze service results into the static snapshot.

Live fields behave as ordinary properties **in the same access**: every
`service.plugin_output` read starts its collector, waits, and returns the fresh
string. It never returns a coroutine, background-fill token, or placeholder.

```python
def describe_memory(graph, asset):
    host = graph.hosts[asset]
    memory = host.services["Memory"]
    return {
        "host": host.name,                         # static
        "installed_bytes": host.hardware.memory.installed_bytes,  # static
        "state": memory.state,                     # live plain int
        "output": memory.plugin_output,            # live plain str
        "observed_at": memory.live.observed_at,
    }

answer = await snapshot.request(reader, describe_memory, asset)
```

The synchronous querying function runs in a worker. Only the enclosing request
is awaited; individual property reads need no await. Livestatus work executes on
the application's existing event loop with its normal connection limit and
configured timeout. Other bot requests can continue while the property waits.
A static-only function causes no live query. Direct live access outside this
request boundary raises `LiveContextRequired` instead of returning old data.

Available host properties (also on monitoring targets): `state`, `plugin_output`,
`last_check`, `next_check`, `last_state_change`, `acknowledged`, and
`scheduled_downtime_depth`. Service/check properties additionally include
`hard_state`, `long_plugin_output`, and `perf_data`. `live` returns the complete
immutable typed observation with `observed_at`. Output and perfdata are preserved
as complete source strings; metric interpretation belongs to further collectors.

Every host/service/component live property access runs its collector again, even
inside the same request. Each call bypasses the reader's collection cache and
obtains a fresh observation. Neither results nor errors are cached for reuse.
Errors propagate from the same property access and never fall back to a previous request. Request cancellation
cancels reads and kills/waits for the socat subprocess. A JSON dump traverses only
static dataclass fields and never activates live properties.

Live requests use the named `host_live` and `service_live` templates in
`queries.yml`. Module logging can be adjusted through the existing single config:

```yaml
logging:
  topology2:
    components:
      live: DEBUG
      livestatus: INFO
```

This adds a topology2 request API. The first-generation planner is not switched
to topology2 by this release.

## Declaration responsibilities (1.0.36)

`queries.yml` is the single catalogue of requests and their bindings:

- `protocol`: Livestatus headers, with the request timeout supplied at execution;
- `queries`: tables, columns, filters, ordering and result limits;
- `collection`: named queries, projection keys, inventory payload columns and
  required-source policy for the static collection pass;
- `paths`: static graph paths and the collectors consuming their observations;
- `live`: owner-to-argument bindings, query references, result identity and
  cardinality, freshness, column-to-property mappings and generated timestamps.

`schema.yml` owns record shapes, scalar types and validity rules, including the
`HostLive` and `ServiceLive` response records. Live text fields accept complete
empty strings without stripping them. Numeric timestamp fields are finite
floats; open numeric range bounds are written as `null`. Types and ranges must
not be placed in the query catalogue.

Python supplies only safe compilation, named-query transport, structural
projection, schema validation, request lifetime and property dispatch. The
live observation classes are generated from the declared response schema;
there is no second handwritten field list or query-name switch in live.py.
No YAML expression or import path is executed. Invalid field links, owner
bindings, query references or scalar constraints fail before a socket request.

For example, to expose the existing service execution-time column as a new
ordinary property, add the column and binding in `queries.yml`:

```yaml
queries:
  service_live:
    # Keep the existing columns and append execution_time.
    columns: [..., execution_time]
live:
  service:
    fields:
      # Keep existing mappings; add this one.
      check_latency: {column: execution_time}
```

Declare its type and validity in `schema.yml`:

```yaml
kinds:
  ServiceLive:
    fields:
      # Keep existing fields; add this one.
      check_latency: {type: float, range: [0, null]}
```

These are illustrative additions, not complete replacement documents. The
requesting function can then read `service.check_latency` in the same access
without a Python field declaration or collector-specific query switch.

Pass the compiled catalogue to `build_reader`; the old query-only argument is
retained as an adapter using the shipped bindings. A selected schema can be
passed explicitly. The Telegram graph2 dump loads and uses both selected files
as one validated catalogue. Reload application code/configuration after edits.

For release 1.0.36, query catalogue version was 2, schema version 5, and static
JSON dump format 4. Release 1.0.37 uses schema version 6 and dump format 5; the
query catalogue retains version 2 with an additive `components` section.


## Nested component Live (1.0.37)

Ordinary property access runs the source function, waits and returns the value in
that same access. A synchronous consumer executes inside `snapshot.request`.
Every later access collects again, including within the same request. Static identity construction, inspection and JSON serialization never
collect live values. No live cache or parent reference is persisted in a host,
component, Redis or dump.

```python
def describe(graph, asset):
    host = graph.hosts[asset]
    cpu = host.hardware.cpu
    memory = host.hardware.memory
    return {
        "iowait_percent": cpu.iowait_percent,
        "load1": cpu.load1,
        "available_bytes": memory.mem_available,
        "cache_bytes": memory.cached,
        "swap_bytes": memory.swap_used,
        "gpus": {pci: {"utilization": gpu.gpu_utilization, "temperature": gpu.temp}
                 for pci, gpu in host.hardware.gpus.items()},
    }

answer = await snapshot.request(reader, describe, asset)
```

The graph contains the following typed component objects. Monitoring targets
without a hardware asset identity receive the same descriptor-based hardware,
storage and network containers; they remain monitoring targets. A GPU PCI address
reported in its service item does not create a host hardware identity or invent
its model/vendor/serial.

| Location | Static class | Request-time record | Main live observations |
| --- | --- | --- | --- |
| `hardware.cpu` | `Cpu` | `CpuLive` | user/system/I/O wait/steal/guest/utilization, load1/5/15, context switches, paging |
| `hardware.memory` | `Memory` | `MemoryLive` | Linux memory categories, cache/slab/huge pages, available/free/used, swap, Windows pagefile |
| `hardware.gpus[pci]` | `Gpu` | `GpuLive` | utilization, encoder/decoder, framebuffer/BAR1 memory, temperature, power |
| `storage.disk_activity[item]` | `DiskActivity` | `DiskLive` | throughput, IOPS, latency/wait, queue, request size, utilization |
| `hardware.disks[key]` | `Disk` | `DiskLive` | same I/O data when the reported identity matches |
| `storage.filesystems[item]` | `Filesystem` | `FilesystemLive` | size/used/free, percent, inode usage, growth/trend |
| `network.monitored_interfaces[item]` | `NetworkEndpoint` | `InterfaceLive` | traffic, errors/discards, packet categories, output queue |
| `hardware.ports[key]`, `network.interfaces[key]`, `network.aggregates[key]` | `Port`, `Interface`, `Aggregate` | `InterfaceLive` | same interface observations on an unambiguous name/index/description match |
| `hardware.sensors[service]` | `Sensor` | `SensorLive` | temperature where reported, state and original status/detail text |
| `hardware.sensor_groups[service]` | `SensorGroup` | `SensorGroupLive` | IPMI `sensors` as typed `SensorReading` objects with reported names/statuses |
| `storage.checks[service]` | `StorageCheck` | `StorageLive` | RAID/BBU/SMART, ZFS pool status/capacity/ARC/L2ARC, NFS mount/export observations |
| `services[description]`, monitoring target `checks[description]` | `Service`, `Check` | `ServiceLive` | all numeric metric labels, status, outputs, timestamps, acknowledgement/downtime |

`Disk IO SUMMARY` stays an aggregate monitoring item; it is not a fabricated
physical disk. Filesystem items do not imply ZFS dataset/pool membership. Legacy
static `fans`, `power_supplies` and `temperature_sensors` label tuples remain
compatible; typed live sensor objects appear in `hardware.sensors`.

Every host/monitoring target has a typed `metrics` mapping for its host check,
including ping round-trip/min/max and packet loss. Every service/check has a
typed `metrics` mapping, including plugins without a
specialized component projection (databases, processes, HTTP, NTP, Proxmox, etc.).
For example, `host.services["Memory"].metrics["cached"].value` returns an exact
`Decimal` parsed from the original `perf_data`, along with its original unit,
warning/critical `Threshold`, minimum/maximum and raw token. Rounded
`performance_data` values are not substituted for the original. Thresholds
support `@`, `~`, unbounded ends and zero; unknown `U` does not become zero.
Duplicate metric names remain in `MetricSet.observations`; keyed access raises
an ambiguity error. Invalid numeric fragments stay visible in the live metric
object's diagnostics and original payload.

`component.live.sources` contains typed `LiveSource` objects with the service
identity and its complete current observation. `component.metrics` exposes each
service's distinct metric namespace. No source is chosen arbitrarily when two
services report the same projected field: that field is `None` with a reason in
`component.live.issues`. An absent source or label also yields no fabricated
value. Ambiguous component identity matches are diagnosed and excluded from
that component's numeric projection; the directly identified monitoring item
and service remain accessible. Transport/timeout/identity failures raise, so a
failed read cannot masquerade as an absent metric.

A source value outside a declared quality range remains observable with a
reason. Memory's `hugetlb > mem_total` relation records a collector scaling
suspicion while retaining the exact reported integer. A non-integral source
value cannot be silently truncated into a byte count. IPMI event-derived `ok`
statuses do not imply temperatures or fan RPM.

Canonical units and ranges belong in `schema.yml`. Filesystem and other fields
marked `checkmk_native` retain source quantities without a guessed conversion
into bytes; raw units and thresholds remain accessible on each `Metric`.
Source-unit selectors and explicit scaling recipes belong to the metric source
projection in `queries.yml`. The current projections do not apply implicit unit
scaling. They do not sum overlapping Linux memory categories.

`queries.yml.components` declares source check commands, item regexes, target
paths/classes, static identity projection and metric-to-property bindings.
There are 9 component families and 167 declared live properties, including the
IPMI sensor collection. Adding a scalar live property to an existing component
requires its typed field in `schema.yml` and its source binding in `queries.yml`;
Python classes are generated from those declarations. New static component
classes are generated from `schema.yml` automatically. A selected catalogue
must be passed to both `build(..., catalogue=catalogue)` and `build_reader`.

Component binding/observation diagnostics can be controlled through
`logging.topology2.components.components` using the same DEBUG/INFO/etc. levels
as other topology2 modules; no Checkmk or transport settings change. Static
component identities and `Cpu.checkmk_descriptions` are resident static
observations. Additional collector captures use the common source-owned storage;
new canonical object types extend `schema.yml`.

Validation uses focused topology2 tests and replay of the supplied Checkmk
samples; it does not claim a production Livestatus connection from this
workspace. Schema version is 6; query catalogue version 2; static dump format 5.

Release 1.0.37 validation (before the per-access freshness correction):
274 topology2 tests passed. Both supplied samples replayed
93 host checks and 4356 service checks (4449 unique reads per request), covering
359 metric names and 19325 numeric observations. All 9 GPUs, 530 filesystem
items and 2245 reported IPMI sensor statuses remained accessible. Both replays
left the static dump unchanged. Inventory-only components with no matching
monitoring check report that absence; it is not a transport failure. Production
socket connectivity and deployment were not exercised here.


## Freshness correction (1.0.38)

Each live property access invokes its collector and returns the newly obtained
value in that same call. Successes and errors are never reused between accesses,
even within one synchronous querying function. `snapshot.request` only provides
safe execution on a worker, access to the event loop, cancellation and static
component/source bindings; it does not cache live results. All live transport
calls bypass the collection-pass cache, and a live declaration with `fresh: false`
is rejected at catalogue loading. Direct named live queries also collect again,
even if a caller omits the freshness flag or passes `fresh=False`.

```python
first = host.hardware.memory.mem_total   # invokes collector
second = host.hardware.memory.mem_total  # invokes collector again
observation = host.hardware.memory.live  # invokes collector again
```

A delivered observation is a plain immutable result of that particular function
call. Reading `observation.mem_total` reads that result; accessing the graph's
live property again runs the function again. A failed access can be retried in
the same consumer and executes a new query. No query/schema/dump structure or
Checkmk/transport setting is changed by this correction.


Release 1.0.38 validation: 109 affected tests passed, covering repeated reads of
hosts, services and components, source changes within a single consumer,
same-consumer retry after a failed read, direct named queries, stale collection
cache bypass, cancellation, schema validation and static snapshot preservation.

## Source completeness and per-access traces (1.0.39)

Schema version 7 and dump format 6 change LLDP `management_addresses` from IP
strings to `ManagementAddress(family, value)` objects. Families are `ipv4`,
`ipv6`, and `mac`; schema `typed_fields` validates each value against its family.
`reported_management_address` retains the original text. Empty source addresses
produce no typed values, and malformed items keep their exact diagnostic while
valid sibling addresses survive. `management_address` remains the first IPv4
compatibility value and is absent for MAC-only or IPv6-only lists. No absent TLV
subtype is invented. Readers of format 5 must adapt their address-list handling;
new exports explicitly identify format 6.

Interface selectors in `queries.yml` recognize `Interface`, `Bonding Interface`
and `Firewall Interface`. `runs.json.components` reports each selector's
selected/matched/unmatched source counts and explicit gaps (host, component,
service, command, pattern). Counts describe source-selector coverage, not a
claim that every inventory object has a monitoring check. Component bindings
remain request-local; known-command selector misses degrade the build and are
included in the final log and manifest.

Known text formats are declared in `queries.yml.paths.*.description`, including
source subtree/field, full-match patterns and named-group output bindings.
Python executes those rules and schema.yml declares the destination fields.
Structured inventory fields take priority; conflicting description values are
reported. OS descriptions keep pfSense/TrueNAS product versions separate from
`Os.base` and `Os.base_version`. Linux uname text can populate the kernel without
inventing a distribution version. A declared Juniper vendor prefix fills the
chassis vendor and retains the original text in `Chassis.description`. Unknown
formats are not assigned invented metadata. Missing product/version/model fields
remain visible, even when a new collector can eventually supply them.

`Run.missing_fields` and `runs.json.quality.missing_fields` describe missing
metadata separately from retained record issues in
`runs.json.quality.observation_issues`. The latter includes exact graph paths,
including mirrored views when an issue is present in both port and interface
objects. Partial status is not suppressed to manufacture completeness.

Every graph live access logs a unique `read_id`, owner/property, identity,
duration and outcome. A component's source reads identify their parent access;
each source `read_id` is also the Livestatus transport `request_id`. Small trace
fields, currently `last_check`, are selected with `trace: true` in queries.yml.
The existing `logging.topology2.components.live` and `.livestatus` levels control
these events. Output text, performance payloads and credentials are not added to
trace events.

To verify the same-access path against the deployed socket, run inside the
application container (or its Python environment):

```sh
python -m nerdush.topology2.probe_live --host node1 --service Memory
```

The diagnostic reads only the selected check twice through `.live`, using
ordinary typed Check/Snapshot objects and declared named queries. It loads only
the `checkmk` section of the existing config; it needs no Telegram token and
performs no all-host inventory collection. Results and correlated logs go to
`/opt/nerdush/topology2-live-probe-<timestamp>.json` and `.log`. Use `--config`,
`--catalogue`, or `--output` to select explicit paths. Existing outputs are never
overwritten. Each access obtains a new Livestatus response, which can still have
the same `last_check` and measured value: querying Livestatus does not force a
new monitoring check. This diagnostic does not change Checkmk or the graph.

Release 1.0.39 validation: 308 affected topology2 tests passed; Ruff and diff
whitespace checks passed. The supplied 03:06 UTC sample replay retained 93
monitoring owners and 4356 services, covered all 412 interface source selectors,
all 359 metric names and 19325 raw metric observations, and performed 11278
transport invocations for 4449 unique query identities without modifying the
static graph. Repeated reads intentionally cause repeated invocations. The
transport in this replay was replaced by supplied data; production socket
freshness is verified separately with the diagnostic command above.

The replay still reports five partial branches: missing OS product/version on
`hamutale-vm`, conflicting kernel observations on `evobmc`, and missing chassis
model/serial plus malformed interface/port MACs on `qfx5110-02`. Previously absent
QFX chassis inventory now retains the known manufacturer, so its missing model
and serial are explicitly visible. These are evidence gaps or conflicts, not
silently rejected rows.

## Process-resident graph (1.0.40)

The bot owns one `Topology2Repository` in `container.topology2`. Telegram's
startup callback awaits its collection and build before initializing the agent
or beginning polling. Static hosts, branches, monitoring objects and indexes
stay in process memory for the lifetime of the bot. Initialization is idempotent,
including concurrent calls. This does not replace the legacy topology used by
existing agent tools.

Query functions reuse the resident objects:

```python
snapshot = container.topology2.snapshot  # immediate static access; no collection

def describe_memory(graph, asset):
    memory = graph.hosts[asset].hardware.memory
    return {"installed_bytes": memory.installed_bytes, "available_bytes": memory.mem_available}

answer = await container.topology2.request(describe_memory, asset)
```

Live properties retain their existing same-access behavior: each property read
executes its declared query, waits, and returns that result. Static startup
collection, graph inspection and dumps do not prefetch Live properties.

`/graph2_dump` exports the current graph from memory without running collection
again. Its manifest adds `source: process_memory`, `generation`, and
`collected_at`; `generated_at` remains the export time. The INFO event
`TOPOLOGY2 resident ready` reports the same generation and collection time,
object counts, source failures, component gaps and elapsed time.
`logging.topology2.components.repository` can adjust these lifecycle logs.

A required-source failure, an empty collection or a build exception prevents
publication and propagates through startup; the bot cannot falsely report a
ready graph. Optional-source failures remain visible in the published graph,
following the policy in `queries.yml.collection`. The transient raw collection
cache is cleared after each attempt.

An explicit `await container.topology2.refresh()` builds a replacement while
requests continue using the previous generation, then swaps it only after a
successful build. Existing callers keep their captured generation; a failed or
cancelled refresh preserves it. There is no periodic recollection or TTL.
Schema version 7, query catalogue version 2 and dump format 6 remain unchanged.

Release 1.0.40 validation: 323 topology2 tests and the logging configuration test
passed. Coverage includes the actual Telegram startup/dump callback bodies,
concurrent initialization, failed startup, optional-source degradation, atomic
refresh with continuing queries, failure/cancellation preservation, dump reuse,
and fresh Live reads without static mutation. Ruff passed on the changed
topology2, configuration, bootstrap and test modules; existing Telegram lint
diagnostics were unchanged. The production startup is verified after updating
and restarting the bot, using `TOPOLOGY2 resident ready` and the dump manifest.

## Historical direct topology queries (1.0.61; superseded by Cypher in 1.0.88)

The former query tool and SQL projection are removed. `query_topology(request)`
accepts `query` containing the direct LQL-style language, or an internal
schema/continuation operation. Results are pinned to a graph generation and a
request scope, with full rows retained independently of the model preview.

```text
GET hosts.hardware.gpus
Columns: host.name AS host, pci_address, model, vendor
OrderBy: host.name
```

Paths and types are generated from this declaration; missing attributes remain
null. `GET schema Gpu Memory` returns semantic field descriptions on demand.
Native Livestatus queries are separate and use the socket, not virtual SQL tables.






