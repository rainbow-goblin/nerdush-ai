# Topology2 normalization

Topology2 owns its code in `nerdush/topology2/` and declarations in `topology2/`.
It does not import the old topology or read Redis. Collectors choose observations
and assemble branches; the common `normalize()` function interprets schema rules.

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

The existing `logging.level` in config.yml controls these package loggers.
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
skipped hosts or incomplete branches mark it degraded. A failed inventory read,
invalid inventory, absent inventory and absent hardware identity have distinct
skipped-host reasons. This is diagnostic status: existing available monitoring
descriptors are still returned and graph collection behavior is preserved.
