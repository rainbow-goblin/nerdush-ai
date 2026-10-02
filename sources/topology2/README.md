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
pfSense descriptions; known exclusions are distinct from malformed values.

Run states are `ok`, `partial`, `absent`, `not_applicable` and `failed`. Absence
means no observations were available; it preserves previous data and its old
observation timestamp. Inapplicability clears an obsolete branch and its indexes
when classification changes. Failure means invalid observations or a source/
processing error. Canonical writes still reject invalid types, ranges, keys and
enums. Incomplete/error logs include host, asset, branch, state and reason.

Dump format version 2 separates `failures`, `partials`, `absent` and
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
objects to text. Observed IPv4 addresses are not filtered by the old identity
policy. Missing enrichment remains missing; IPv6 is outside this schema version.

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
condition. DIMMs distinguish missing/duplicate locator, missing attributes and
normalization errors; ports distinguish missing MAC and duplicate keys.
MAC reasons distinguish zero, broadcast, multicast, malformed format and wrong
source type without requiring raw value previews. Network
decisions distinguish address, prefix, device, route target and gateway errors.
LLDP distinguishes unresolved local port, missing neighbor identity and multiple
neighbors exceeding the current single-neighbor schema. LLDP incomplete runs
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
