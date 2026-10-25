# Source-owned topology, 1.0.84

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
dump format 8 and schema version 14.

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

From 1.0.84, schema applicability is checked before registration extractors and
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

Ansible's interface projection declares `address_only_fields` for supplemental
address records. If such a row contains only valid address/prefix facts already
present on exactly one full source interface, it remains in `sources.raw` rather
than becoming a second canonical interface. Names, suffixes and shared MACs do
not determine ownership. Unmatched, ambiguous, conflicting or independently
described rows remain separate observations. This normalization applies on the
next normal graph build; upgrading does not recollect or mutate the published
generation.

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

## Setup fact semantics and source comparisons

Linux IPv4 objects, FreeBSD IPv4 lists, IPv6 lists and numeric text prefixes
project to the same Address form. Reported netmasks are used only when no prefix
is supplied; an invalid or missing prefix is a real network coverage gap. Port
coverage is independent of address coverage, but a listed interface without a
record cannot authorize clearing previous hardware ports. Scoped IPv6 source
addresses retain their interface scope.

CPU mappings declare platform applicability and variants. FreeBSD setup reports
`processor_count` from the logical CPU count: it populates `vcpus`, with sockets
and physical core topology left absent. Linux's separate socket/core/thread
facts remain distinct. Speed -1 and placeholder MACs mean unavailable evidence;
other malformed values remain visible issues.

Reconciliation rules are declared in schema.yml: exact SMBIOS UUID byte-order
equivalence, case-insensitive codenames, named OS product families and numeric
version-prefix equivalence only within `os.version`. Full product names with
different numeric releases and actual kernel/component changes still conflict.
Preferred canonical values and both source patches keep their provenance. A
truly different hardware UUID still quarantines the source patch; its sanitized
current raw capture, capture timestamps and explicit identity conflict remain
available for auditing.

Ansible declares `raw_selection: declared`: unselected user/runtime/environment
facts are intentional exclusions, not failed preservation. Safe selected facts
still retain their actual types, and malformed selected data is diagnosed.

Calendar BIOS dates normalize declared four/two-digit-year formats to ISO text.
`topology.enrichment.checkmk_inventory_timezone` specifies the timezone in which
the Checkmk site encoded numeric calendar dates. This deployment declares
`Asia/Jerusalem`; another site must declare its own zone. Omitting the setting
preserves historical UTC decoding. It affects BIOS calendar dates only, never
source capture timestamps. Genuine release-date changes still conflict.

System form factor is projected into Server from Checkmk's hardware/chassis
subtree even where the appliance Chassis kind is inapplicable. Product/model
role evidence takes precedence over packaging-only roles, while conflicting
product roles and physical/guest observations remain visible. The Supermicro
H8DA8/H8DAR model family is declared as server equipment; no host-name rules
are used. A refresh can revise a retained packaging-only role from new model
evidence.

## DNS observations

`dns_resolution` in `config.yml` controls a shared asynchronous resolver used by
graph publication and the model-visible `resolve_dns` tool. `servers` overrides
the resolver list; an empty list inherits the explicitly configured
`network_discovery.networks[].dns_servers` and `nmap_dns_servers`. There is no
system, search-path or public DNS fallback. Every server is queried separately
so conflicting DNS views remain visible.

During startup and explicit topology refresh, bounded discovery reads canonical
names/addresses, network mount authorities and DNS-like strings in retained
storage, network, hardware, service, OS and sanitized source data. Fixed
Ansible/SSH reads of `/etc/fstab` retain only network mount authorities and line
references, excluding mount options and credentials. Search suffixes come from
configured `search_domains` and the reporting host's `network.dns_search`.
Acquisition, discovery, question, record, depth and operation limits are explicit
partial evidence. Disabling `enrich_topology` keeps the tool available;
disabling `enabled` removes the tool and graph acquisition.

Cross resolution follows A/AAAA, CNAME and PTR answers and forward-checks PTR
names through the same resolver. `Snapshot.dns_lookups` retains positive,
negative and failed questions with server, original times and TTL;
`dns_resolutions` retains source references, candidate assets and conflicts.
`Host.dns_names` associates a name only when every returned address belongs
uniquely to the same existing asset and completed DNS views do not conflict.
A new IP can be attached through an exact registered name only after complete,
consistent A/AAAA evidence from every configured resolver. A registered name
resolving to another known asset is a conflict, not a reassignment.
DNS never creates or merges hardware identities. An indirect name belongs to
its address owner, not the host reporting the mount or text. Unknown/shared IPs,
unconfirmed PTRs and split DNS remain inspectable without an alias assignment.

DNS-only locators expire at their supporting TTL; they do not become permanent
reported aliases. Retained graph evidence remains visible with its original
age. Queries, dumps and index rebuilds do not perform DNS I/O. The tool returns
a normal `result_ref` usable via `CALL topology.result`, supports explicit
forward/reverse/cross modes and TTL-cache bypass, and leaves the pinned graph
generation unchanged. Refresh publishes an independently staged generation.


## Network discovery

`/live_discovery nmap [network_id|all]` runs `fping → nmap fast` over the
configured ranges. Fping filters targets; fast nmap retains its common TCP port
profile, reverse DNS flags and per-host cache lifetime. Deep discovery is removed:
there are no all-port, UDP, OS, service-version, NSE or traceroute probes.
`/live_discovery fping [network_id|all]` refreshes reachability;
`/live_discovery show [network_id|all]` reads caches without network probes.
The command uses the normal Telegram authorization wrapper.

After fast nmap completes, a normal staged topology refresh publishes cached
observations before DNS enrichment. Startup and other topology refreshes reuse
valid fast caches without launching fping or nmap. Fping cache expiry does not
discard independently valid fast observations. Old deep cache records are
ignored, including for display and asset association; they expire normally.
No automatic network scan schedule is added.

| Evidence | Graph location |
|---|---|
| Full fast rows, including addresses, reported names and common open TCP ports | `Host.sources.network_discovery.raw.objects[network_id/fast/ip]` |
| Associated address with no fabricated interface or prefix | `Host.network.discovered_addresses[ip]` |
| Source, original observation time and association validity | `Host.resolution.branches["network.discovered_addresses"].origins[ip]` |
| DNS-verified names with lookup keys and TTLs | `Host.dns_names[name]` and root `dns_lookups` / `dns_resolutions` |

Association combines exact IP, MAC and registered-name evidence. Conflicting
or shared owners remain ambiguous; names cannot create or merge hardware assets.
Name-only association needs complete, consistent forward DNS in every configured
view, and expires with either the fast observation or DNS proof, whichever comes
first. Hosts absent from Checkmk may be skipped. Indirect mount/fstab references
retain the reporting client, while the resolved name belongs to the server asset.

Original observation times survive capture and queries. Expired scan observations
stop resolving assets unless independent inventory evidence owns the locator.
Scan validity is the fast cache lifetime, separate from DNS RR TTL. The Ansible
DNS projection preserves nameservers and search domains alongside interfaces.

## LLDP endpoint resolution (1.1.38)

Checkmk `port_description` and adapter `neighbor_port_label` populate the
canonical neighbor `port_label`; `system_description` remains device text.
The existing generation identity postings resolve host names, management IPs,
chassis MACs and complete unicast port MACs. Unknown advertised product names
supply no identity. Known conflicting identifiers and duplicate candidates stay
unresolved. Original observations remain unchanged on the directed LLDP edge.

A numeric remote ID requires an exact index candidate (including an explicitly
parented logical interface) and unique reciprocal host/endpoint evidence. Reverse
confirmation can use a NIC MAC even when its advertised system is a product name.
Multiple logical interfaces sharing a MAC collapse only through explicit parent
chains to one physical interface; missing parents, cycles and multiple roots
remain ambiguous. Query wrappers and identity lookups reuse the pinned generation;
no collector is invoked. `SemanticLink.resolved` still means host resolution,
whereas a `Port -[:LLDP]-> Port` edge proves a unique pair of port endpoints.

After a user correction the answer instructions require checking retained field
semantics and selection suitability, then acquiring only missing resident fields.
The answer validator remains structural; it does not decide semantic labels.
Deterministic regressions cover collection, identity, query and saved-result
rendering; these do not establish live model adherence to the revised prompt.
