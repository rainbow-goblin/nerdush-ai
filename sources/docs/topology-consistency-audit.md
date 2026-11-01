# Topology consistency audit — 1.1.61

The audit starts at main c58fc188c59019760e71b24020c17a8b534ee685
(1.1.60). It follows 210 main-history entries back through the introduction of
topology2 (a00e7a5a0890aea4f22f76959062ee43c84d64be), with detailed review
of the 33 schema-changing commits since YAML centralization. Historical
changes are mapped to their surviving consumers; retired graph/query engines
are not restored.

## Identity contract confirmed in code

5dad51566f1f (1.1.54) introduced identity.entities, EntityReference
and EntityIndex in the existing GraphIndexes bundle. 766ae3ca6cff
(1.1.55) propagated exact references through query selections and memory.
Identity is a declared kind, typed key components, typed scope components and,
where required, a generation. Native IDs do not require a Host. Equal locator
values never merge records. Names, IPs, MACs, placement and organizational
attributes are not substitutes for an exact identity.

Production currently declares Host, MonitoringTarget, Port, Interface and
Subnet identities. Explicit offline fixture declarations exercise arbitrary
native/scoped objects without introducing a cloud or Kubernetes collector.
The legacy Host reverse-reference view remains explicitly Host-specific;
generic callers use topology.resolveIdentity and infra.entityRef.

## Historical changes and current consumers

| Change chain | Surviving contracts checked | Outcome |
| --- | --- | --- |
| 1.0.26–43: topology2, normalization, resident graph, legacy removal | Generated records, merge/build, source bindings, dump, current query entry points | Preserve the single topology2 engine; generic dump roots corrected |
| 1.0.61–80: direct queries, enrichment, indexes, YAML/classes | Schema paths, typed scope rows, owner context, whole-label scan coverage, rebuilt postings | Typed location addresses now agree between scan and traversal |
| 1.0.82–106: source-owned observations, hardware and semantic indexes | Patches/resolution, compatibility provenance views, semantic records and reverse maps | Equal-name owners no longer overwrite one another |
| 1.1.02–15: lineage, field roles, DNS/discovery, saved generations | Canonical origins, source ages, static/live separation, selection lineage | Container traversal now retains only consumed leaf evidence globally |
| 1.1.17–19: pfSense and configured dependencies | Provider source ownership, DNS target candidates, forward/reverse edges, overview | Provider keys and edges use canonical owners, retaining collisions |
| 1.1.20–24: disks, bridges, VLAN/MTU, switches, NETCONF | Declared fields, scopes, canonical Port/Interface references, field aliases, provenance | Existing schema-generated propagation retained; no new identity inferred from interface names or MACs |
| 1.1.26–32: reconciliation, network queries, retained types | Publication order, subnet roots/edges, record schemas and nullable paths | Derived subnets indexed before queries; overlapping CIDRs remain ambiguous without an exact binding |
| 1.1.37–38: context map and LLDP identity | Semantic links, placements, indexed locator intersections, reusable overview | Semantic LLDP now uses the same locator intersection as canonical edges |
| 1.1.39–41: canonical field references and deduplication | Compaction, shared immutable leaves, snapshot ownership, serialization round trips | Failed or cancelled reindex cannot publish compacted roots with an old bundle |
| 1.1.42–50: presentation, GPU/NFS/DNS and retention | Semantic inventories, source operands, retained rows, table/pager contracts | Existing field sharing retained; owner mappings corrected |
| 1.1.53: retired runtime removal | Current engine/tool declarations and settings | No removed resolver, graph or validator restored |
| 1.1.54–55: extended identity and memory v3 | Generic typed keys/scopes, generation and native lifetimes, sidecars, Redis/archive reuse | Nested parent/path references now survive with original identities |
| 1.1.56–60: resolver, archive paging, human display, saved views, NFS, function discovery | Ambiguity, exact cursors, scalar refs, nullable metadata, presentation reuse, executable signatures | Existing contracts retained and exercised with the extended identity regressions |

## Corrections and regression evidence

| Previously inconsistent boundary | Corrected behavior | Regression |
| --- | --- | --- |
| Selected parent or graph path → nested entity | Preserve original typed sidecars; validate kind/generation on reuse; never resolve by current name | Nested native scopes, replacement generation, Redis/archive, repeated reuse, corrupted child binding and path-node tests |
| Canonical shared record → query location | Use typed field/key/index paths and enclosing owner; recover the exact indexed scope | Same Python record under two native scopes, indexed scan and explicit traversal |
| Canonical owner → semantic/provenance maps | Keep canonical pointers; use collision-safe owner keys while preserving display names | Duplicate names, uppercase owner, source views, repository helpers and overview |
| Provider record → configured relation/edge | Hash typed root/key operands and bind to the exact provider | Two equal-named providers with identical configuration |
| Interface prefix → Subnet → resolver | Materialize canonical records before indexing; preserve exact network IDs and ambiguity | Scan/edge/resolver agreement, overlapping CIDRs, reverse traversal and removal |
| Reindex stages → published snapshot | Finish compaction, roots, postings, entity index and semantic projection before publication | Injected late failure plus existing cancellation and pinned-generation tests |
| LLDP locator evidence → semantic peer | Reuse canonical intersection; unknown product names cannot suppress known management addresses | Management-address match and conflicting known name/IP |
| WITH/UNWIND → selected evidence | Do not treat traversed containers as consumption of every descendant | Leaf name/IP excludes DNS; requested DNS and whole records retain it |
| Declared root → graph dump | Enumerate declared record roots, keeping diagnostics/postings separate | Native object root without Host survives compact dump round trip |

test_topology_consistency.py contains 19 executable regression cases.
The original 1.1.60 tree fails 14 of the first 16 cases; the remaining two
are positive controls that retain requested DNS/whole-record evidence.
The dump-root and provider cases additionally test omissions exposed by the
backward code review. Existing generic identity, ambiguity, native lifecycle,
archive, normalization, field-reference and whole-label index tests are reused.

## Supplied dump replay

The offline replay uses the complete 1.1.59 archive, SHA-256
00b3dd4a35a689b32ad2d90499aef8af4342a399c01982c423001772129551f1,
generation topology2-42cb2f3c7335465c90e71b215aed20e2.
Every populated identity kind agrees between canonical scope rows, label scans
and exact references: 67 Hosts, 7 MonitoringTargets, 453 Ports,
1155 Interfaces and 48 Subnets.

The semantic projection retains 1122 NFS mounts, 22 NFS exports, 53 GPUs,
239 LLDP observations and 755 configured relations. Every semantic record has
its canonical owner pointer in the corrected tree. The original tree lost the
owner on all configured relations and on one Host/subnet projection.

The six physical-port rows for node1 match all original MAC, speed, MTU,
driver and nine IPv4/CIDR values. Network, container traversal, hardware parent
and NFS query row hashes match the original tree. Saving the hardware parent
retains all six Port references; the original tree retained none. Redis/archive
replay preserves those exact references. Container traversal drops the nine
unconsumed DNS evidence groups present in the original result; explicit NFS
DNS operands remain selected.

## Boundaries

This is source, synthetic-regression and offline-dump evidence. It does not
establish production deployment, collector connectivity, natural-language
acquisition success or Telegram client rendering. Runtime was last observed at
1.1.59; the operator applies releases through the existing update and restart.
No Redis wipe, Docker build, collector installation or remote deployment is
part of this audit. Existing live acceptance cases remain open until replayed
after application of the release, including exact archive cursor handling.
