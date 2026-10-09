# Source-owned topology, 1.0.83

`YAML/enrichment.yml` declares the sources, adapter symbols, applicability,
probe dependencies, acquisition operations and projection references.
`YAML/queries.yml` remains the Checkmk collection and live binding catalogue;
`YAML/schema.yml` owns canonical types, normalization profiles, reconciliation
and indexes. Operator switches, priorities, credentials and bounds remain in
the single `config.yml`.

The loaded registry validates every configured switch and priority. `checkmk`
is accepted as the historical alias of `check_mk`; published evidence uses
`check_mk`. An omitted additional switch is disabled. The shipped policy enables
only Checkmk. Existing transport enable flags still apply. Enabled collectors
must occur in `topology.enrichment.source_priority`; disabled collectors may
remain in that list but contribute no data. One enabled static inventory
backbone is supported, together with independent remote sources.

## Graph contract

| Path under `hosts.<asset>` | Meaning |
| --- | --- |
| `hardware`, `network`, `storage`, `os`, `services` | Reconciled canonical query views |
| `sources.<collector>.raw` | Typed, sanitized source captures; no raw software inventory or credentials |
| `sources.<collector>.patch` | Normalized contribution in canonical Host field shapes |
| `sources.<collector>.metadata` | Adapter, attempt/observation times, acquisition state and optional content hash |
| `sources.<collector>.coverage.<branch>` | Completeness, issues, original leaf origins and refresh state |
| `resolution.branches.<branch>.origins.<leaf>` | Origin of each selected canonical value, including contributors |
| `resolution.conflicts` | Competing sanitized values, branch/path, source and reason |
| `resolution.classification` | Equipment classification decision diagnostics |

Raw values and conflict values use the existing `ExtensionObject` typed JSON
pointer representation. `patch` reuses Host fields through schema `fields_from`
and excludes `sources`/`resolution`, so a future canonical field needs no second
declaration. `$host` denotes a host-header contribution; `$value` denotes the
empty leaf path in the serialized origin map.

Build-time working tables are released when the graph is sealed. The existing
`inventory_observations`, `inventory_origins`, `inventory_report` and
`inventory_lldp` APIs derive compatibility views from source records;
`host.extensions` and its read query path derive raw source views, including
the historical `checkmk` key. New dumps serialize `sources` and `resolution`
without an independent `extensions` copy. Export consumers must account for
dump format 8 and schema version 13.

Acquisition yields a `BranchObservation`, then normalization and source
reconciliation yield a `Fragment` for the existing `merge()` contract. Origins
retain the source's actual observation time. Checkmk captures with no source
timestamp keep `observed_at: null`; collection time is `attempted_at`, not an
invented measurement time. Checkmk-only builds use this same chain.

Complete observations can remove that source's vanished objects. Partial
observations retain its previous missing values and their original times;
failed acquisitions retain previous evidence where the existing reconciliation
policy permits and record the failed attempt. A source cannot refresh another
source's observations. Disabling a source removes its contributions from the
next generation; confirmed replacement identities cannot inherit the former
machine's evidence. Required acquisition/build failures preserve the current
published generation. Identity disagreements and ordinary value conflicts keep
the existing quarantine and priority rules.

Asset allocation, monitoring targets, subnet roots and user query paths retain
their contracts. Index diagnostics separate `canonical_scopes` and
`source_scopes`; canonical object totals do not add source copies. There is no
dump importer or persisted identity restoration.

## Applicability and diagnostics

From 1.0.83, schema applicability is checked before registration extractors and
remote projection normalization. Unknown platforms retain typed observations
until classification becomes available; registration rechecks current and
retained branches, and publication checks the final platform. Excluded branches
have `state: not_applicable`, `complete: true`, no value patch, no origins and no
missing-field issues. Exclusion does not imply an acquisition failure. A UUID
reported by the raw inventory can still identify a device whose canonical form
is Chassis rather than Server.

`runs.json.quality.observation_issues` contains canonical record issues only.
`quality.source_issues` contains source/branch coverage and raw preservation
issues with their owning source; it does not recount mirrored patch issues.
Acquisition failures remain in `source_failures`, and required missing canonical
fields remain in `quality.missing_fields`.

## Live data

Live is a virtual graph view, including `host.live`, `service.live` and declared
CPU, memory and other component properties. Each access performs its declared
Livestatus query within `snapshot.request`. No live value is retained in the
static graph or dump, and repeated accesses do not reuse an earlier result.
Reading Livestatus does not force Checkmk to execute a new monitoring check.

## Adapters

| Source | Adapter | Acquisition declarations |
| --- | --- | --- |
| `check_mk` | `CheckmkAdapter` | Existing `queries.yml` bindings |
| `ansible_facts` | `SetupAdapter` | Setup-only playbook and normalization profiles |
| `netconf` | `NetconfAdapter` | RPCs, system fields and supported reply parsers |
| `snmp` | `SnmpAdapter` | Inventory/interface/neighbor operations and columns |
| `ssh` | `SshInventoryAdapter` | Linux/FreeBSD read commands and parser capabilities |
| `pfsense_config` | `PfSenseConfigAdapter` | SCP path, safe retained sections and projection profiles |

SSH and pfSense SCP share the existing inventory credential resolver and
OpenSSH transport while retaining different source records. SSH frames multiple
declared reads in one connection and reports failed/invalid operations as
partial evidence. pfSense parses the XML in Python and stores only the safe
allowlisted representation. Original XML, passwords, keys and certificate
material do not enter graph captures. Existing transport output limits and
timeouts remain active.

## Add a source

1. Add a named entry to `sources` in `enrichment.yml`, referencing an existing
   adapter as `nerdush.topology2.collector_adapters:<Class>`. Declare phase,
   applicability, required capabilities, acquisition operations and projections.
2. Reuse profiles in `schema.yml`; add a profile or canonical kind/field only
   when the source actually provides new semantics. Checkmk collection bindings
   belong in `queries.yml`, rather than a duplicated catalogue.
3. Add the source switch and desired priority to `config.yml`. If an existing
   adapter supports the operations, no dispatcher change is required.
4. Verify full/partial/failed refreshes, removal, origin times, exclusion rules
   and the new source's query/dump shape before enabling it on real devices.

A new transport implements an adapter with `validate(spec)` and async
`acquire(target, settings, standard)` in `collector_adapters.py`. Batch adapters
return host-keyed `(payload, observed_at, complete)` results; individual remote
adapters return `(payload, complete, issues)`. The common executor owns source
selection, concurrency, timeouts, failure isolation and projection dispatch.
Transport-specific parsing remains Python. YAML is repository-controlled code
configuration; it is not accepted from end-user query text.
