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
