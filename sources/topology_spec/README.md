# Topology2 normalization

Topology2 owns its runtime code in `nerdush/topology2/` and its declarative contract
in `topology_spec/`. The latter is a specification directory, not another resident
graph: `schema.yml` defines types and meanings, while `queries.yml` defines collection
bindings and its `llm` section defines the SQL tool's instructions, examples and
result lifecycle. Cross-domain response rules belong in YAML prompts/configuration; Python
contains generic execution and rendering algorithms, not hardware- or device-specific
answer templates.
It does not import the old topology or read Redis. Collectors choose observations
and assemble branches; the common `normalize()` function interprets schema rules.

## Current runtime: 1.0.52

See the [active architecture](../docs/architecture.md) and
[release contract](../docs/releases/1.0.52.md). Static data is collected into the
topology2 graph and projected once into native DuckDB tables per generation. Live
observations are bulk-refreshed into native tables on their configurable TTL; SQL
reads never invoke per-row source functions. `/live_crit` remains an independent
direct Livestatus query through socat.

The model-visible tool accepts only `request.operation: query` with DuckDB SQL,
optional Live scope and full-scope SQL summaries. The complete schema is embedded
in its description, composed from `schema.yml` and `queries.yml: llm`. Telegram
paging uses retained presentation rows without another SQL or LLM call.

The implementation notes below record earlier releases. Their handwritten query
DSL, model-visible `schema`/`continue`/`read_result` operations and request-time Live
read behavior are historical, not the current LLM contract.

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
classes must also be added to `records.py` and the schema. A selected catalogue
must be passed to both `build(..., catalogue=catalogue)` and `build_reader`.

Component binding/observation diagnostics can be controlled through
`logging.topology2.components.components` using the same DEBUG/INFO/etc. levels
as other topology2 modules; no Checkmk or transport settings change. Static
component identities and `Cpu.checkmk_descriptions` are the only new persisted
observations. Unknown extensions from future collectors such as Ansible facts
require a proposed schema placement and user review before implementing a
separate storage location.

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

## Unified graph query tool (1.0.41)

`query_topology2(request)` is one model-visible, read-only interface to this
graph. It accepts `operation: schema`, `query` or `continue`. It captures only
the resident `Topology2Repository` generation and uses its Live properties.
It does not refresh static data or consult another topology. Its results also
bypass the shared tool runtime's legacy static-view projection.

The tool description is generated from `schema.yml` and `queries.yml` by
`topology2/query_schema.py`. Schema version 8 adds semantic descriptions for all
504 existing record fields and 35 fields describing existing graph side tables
and parsed metric containers. Query-only shapes describe `Snapshot`, `Run`,
`ComponentReport`, `SelectorCoverage`, `SelectorGap`, `MetricSet` and candidate
asset sets. They do not create another graph or another storage source. Static
record shapes, collection rules, Live projections and query catalogue version 2
are preserved.

Every type field is described once with its meaning, declared unit, validity
rules and applicability. Live owner bindings, exposed direct aliases, source
commands, metric names, accepted source units and conversions are composed from
the existing query catalogue. Type references define all available paths,
including recursive `Dataset.filesystems`; there is no separately maintained
expanded path list. Adding a queryable field requires its semantic description
in the existing schema. The tool fails early if a description is missing.

### Request syntax

Schema discovery does not read any graph/source data and is optional because
the full field catalogue is already present in the tool description:

```json
{"operation":"schema","kinds":["Host","Memory","MemoryLive","Snapshot"]}
```

A query binds a root to an explicit alias. Roots are all twelve Snapshot fields:
`hosts`, `monitoring_targets`, `subnets`, `source_failures`, `skipped_hosts`,
`runs`, `component_report`, `by_name`, `by_ip`, `by_mac`, `by_serial`, `by_branch`.
The additional root `graph` binds Snapshot itself. Maps enumerate values and
retain their original keys as `alias.$key`; lists/sets enumerate elements.
`alias.$value` selects the bound object. Run tuple keys serialize as arrays.
All candidates in identity indexes are retained; the executor never chooses
the first match. `by_branch` is an index of limited depth, so use actual branch
traversal when complete deep coverage matters.

Use dotted paths for ordinary identifiers. Use arrays of segments for exact
map keys containing dots/slashes or for zero-based list indexes. `*` projects
all items into a list; quantifiers and joins retain same-item correlation.

```json
{
  "operation":"query",
  "from":{"root":"hosts","as":"h"},
  "pre_where":{"op":"gt","args":[
    {"path":"h.hardware.memory.usable_bytes"},
    {"literal":322122547200}
  ]},
  "select":[
    {"name":"host","value":{"path":"h.name"}},
    {"name":"ram_bytes","value":{"path":"h.hardware.memory.usable_bytes"}},
    {"name":"used_percent","value":{"path":"h.hardware.memory.live.mem_used_percent"}}
  ],
  "order_by":[{"column":"ram_bytes","direction":"desc"}]
}
```

This static prefilter narrows owners before requesting fresh memory readings.
The explicit pipeline is `from -> pre_where -> joins -> where -> select OR
group_by/aggregates -> having -> distinct -> order_by -> page`. Joins execute
in the requested order; there is no inferred relationship or hidden filter
reordering. `pre_where` may refer only to the base alias. `having` uses alias
`r` for projected columns.

Expressions contain exactly one of `path`, `literal` or `op` with `args`.

| Family | Operators |
| --- | --- |
| Comparison | `eq`, `ne`, `gt`, `ge`, `lt`, `le`, `in`, `contains` |
| Text | `starts_with`, `ends_with`, `lower` |
| Logic/presence | `and`, `or`, `not`, `exists`, `is_null`, `coalesce` |
| Collections | `len`, correlated `any`, `all`, `none` |
| Arithmetic | `add`, `sub`, `mul`, `div` |
| Aggregates | `count`, `count_distinct`, `sum`, `avg`, `min`, `max`, `collect` |

Quantifiers use `collection`, `as` and `where` rather than `args`:

```json
{
  "operation":"query",
  "from":{"root":"hosts","as":"h"},
  "where":{
    "op":"any","collection":{"path":"h.services"},"as":"s",
    "where":{"op":"and","args":[
      {"op":"eq","args":[{"path":"s.checkmk_description"},{"literal":"Memory"}]},
      {"op":"ge","args":[{"path":"s.live.state"},{"literal":1}]}
    ]}
  },
  "select":[{"name":"host","value":{"path":"h.name"}}]
}
```

Both predicates refer to the same service. `any(empty)=false`,
`all(empty)=true` and `none(empty)=true`. UNKNOWN propagates unless another
item/operand determines the result. Comparisons against unavailable values,
including `ne`, are UNKNOWN; filters keep only TRUE and count UNKNOWN inputs.
Unpopulated graph fields and failed Live reads serialize as null with issues;
zero, false and empty collections remain real values. Explicit JSON literal
null is distinct from an unavailable path in presence predicates.

Joins accept `from: {path: ...}` or `from: {root: ...}`, an alias, `type: inner`
or `left`, and an optional `on` expression. Cross-root joins require `on`.
For example, bind `h.network.interfaces` as `i`, join root `subnets` as `n`
with `eq(i.network_id,n.$key)`, and select `i.$key`, `n.cidr` and any requested
interface Live fields. Left joins preserve unmatched bindings as unavailable.
LLDP names, shared addresses and monitoring parents remain evidence rather
than automatically inferred identity, reachability or causal edges.

Grouped requests replace `select` with named `group_by` expressions and named
`aggregates` (`op`, optional `value` for row count). Joins multiply rows: use
`count_distinct` on asset keys to count unique hosts. Aggregate coverage reports
input, known and omitted counts per group/column. Empty ungrouped count is zero;
empty sum/avg/min/max is null. Unknown values never become zero in a sum.

### Live, precision and exact continuation

Selecting a static object/branch serializes only its actual declared fields;
it does not expand virtual Live properties. Explicit `.live`, `.metrics` or
declared direct aliases request Live. Fields of one owner share one fresh
observation during a query; a new query reads again. Actual source queries,
including a component's contributing services, count against `max_live_reads`.
There is no claim of a simultaneous atomic observation across different owners.
Component sources retain service identities, observation timestamps and issues.
`observed_at` is retrieval time; `last_check` is the Checkmk execution timestamp.
Resident `collected_at` does not establish freshness of each retained branch:
inspect owner-function `runs` and `source_failures` for that evidence.

Raw metric decimals serialize as `{"decimal":"exact digits"}`. The same form
is accepted as an arithmetic literal. Finite addition/subtraction/multiplication
preserve digits; repeating division/averages use at least 28 significant decimal
digits. `MetricSet.observations` preserves duplicate labels and original tokens;
direct ambiguous label lookup reports an issue. Component metric namespaces
remain separated by service description. `checkmk_native` retains plugin scale;
do not infer a conversion or combine different units. The descriptions identify
huge-page mappings whose declared byte unit must be checked against source data.

Results contain generation, collected_at, coverage, issues, Live provenance,
aggregate coverage, `query_complete`, `delivery_complete` and `next_cursor`.
Execution/known-value completeness is separate from delivery completeness and
does not assert complete source inventory. Continue through the same tool:

```json
{"operation":"continue","cursor":"<next_cursor>"}
```

Each page has a different cursor, so the existing identical-call budget permits
continuation. A cursor is idempotent and tied to the active request scope. All
pages retain the original materialized result, graph generation and Live
observations even after refresh. No later page reads a source again. Expired or
evicted cursors require a new query. Cells exceeding `page_chars` are delivered
as `row_fragment` entries: concatenate `json_text` in `offset` order for each
`row`, then parse once. Values are never summarized or silently truncated.
The existing evidence delivery layer can also split a tool envelope when the
remaining model input window is smaller; read its evidence parts as instructed.

All work/row/depth/read/time/result/cursor limits live in
`config.yml: agent.topology2_query` and the existing Pydantic config model.
Exhausted execution/size budgets return explicit errors with no partial totals.
Partial source failures preserve usable rows and report gaps/omitted inputs.
The existing `collector_sources.cache` switch gates resident graph evidence;
`collector_sources.checkmk` gates Live. Schema remains available when either
source is disabled. The tool result cache is disabled to preserve fresh reads.

There are no new dependencies, arbitrary commands, Python/SQL evaluation,
source queries supplied by the LLM, or changes to graph persistence/refresh.



## E0 runtime and result references (1.0.42)

Topology2 is now the sole infrastructure source for E0. Startup Static collection
and existing request-time Live remain; no periodic refresh is scheduled. See the
[active E0 architecture](../docs/architecture.md).

Every successful graph query returns `result_ref`, identifying its full immutable
selection for the current turn. `present_answer` can render all rows and exact
numbers using that reference. Full display does not imply full model review.
`continue` advances graph pages without repeating Live reads. If serialized
results were split or removed from the model window, call the same tool with
`{operation:read_result,evidence_refs:REFERENCE,start_part:1,max_parts:4}` and
advance its `next_part`. This operation only reads current graph-tool evidence.

References/cursors are isolated between requests and discarded after the turn.
Active selections remain available across slow model calls and are not evicted by
other turns. Per-turn retention exhaustion returns an explicit error before a new
collection. Other existing graph execution/page limits remain unchanged.
