# Topology2 normalization

Topology2 owns its code in `nerdush/topology2/` and declarations in `topology2/`.
It does not import the old topology or read Redis. Collectors choose observations
and assemble branches; the common `normalize()` function interprets schema rules.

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
Available modules are build, collectors, dump, identity, inventory, livestatus,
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

Live fields behave as ordinary properties **in the same access**: the first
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

Repeated fields of one host/service share one completed observation within the
request, for a consistent answer. Every new request bypasses the reader's
collection cache and obtains a new observation. Errors propagate from the same
property access and never fall back to a previous request. Request cancellation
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

Query catalogue version is 2; schema declaration version is 5. Static JSON dump
format remains 4 because the serialized static object shape has not changed.
