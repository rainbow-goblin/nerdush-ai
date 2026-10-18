# Junos NETCONF inventory

`config.yml` enables `topology.collectors.netconf`. Inventory authentication and
the existing `juniper_netconf` group select targets; no host names or addresses
are embedded in the parsers. `YAML/enrichment.yml` declares the read-only RPCs,
their parsers, independent coverage scopes and canonical projections.

| Nested Host path | NETCONF evidence |
| --- | --- |
| `hardware.chassis`, `os` | Product identity, serial and firmware |
| `hardware.modules` | Chassis hierarchy, revisions, part numbers, serials and CLEI |
| `hardware.routing_engines` | RE model, role, installed/usable RAM, boot information and collection-time readings |
| `hardware.memory` | RAM of one reported RE, explicitly marked `scope: routing_engine`; multiple REs are not summed |
| `hardware.forwarding_engines` | Installed FPCs, their separate RAM and collection-time readings |
| `hardware.ports.*.transceiver` | Transceiver identity at a unique FPC/PIC/port location |
| `hardware.ports.*.optics` | Per-module and per-lane DOM readings at collection time |
| `hardware.environment`, `hardware.alarms` | Environmental component and alarm snapshots |
| `hardware.virtual_chassis_members` | Reported virtual-chassis member identities and roles |
| `network.interfaces` | Physical/logical records, explicit parent/master, ifIndex, capacity, MTU, encapsulation and addresses |
| `network.aggregates` | Explicit LACP/aenet membership and Actor/Partner/Protocol observations |
| `network.vlans` | Both EX and ELS VLAN formats, active markers and separate instance observations |
| `network.interfaces.*.lldp_neighbors` | LLDP peer evidence including local parent, remote descriptions, ID subtypes and management addresses |
| `network.neighbor_table`, `network.mac_table` | ARP/ND and forwarding-table observations; neither creates physical LLDP links |
| `network.routes` | Protocol, table, preference, activity and explicit next hops |
| `storage.filesystem_inventory` | Filesystems and reported block/usage counts, separate from physical disks |
| `os.uptime` | Collection-time boot, uptime and last-configuration observations |

The collector batches the fixed inventory RPCs in one SSH session. A second
batch requests optics only for uniquely identified physical interface names
observed in the first reply. Unsupported optical reads do not invalidate the
independent interface/MTU observation. Complete delimiter-terminated RPC replies
survive a later SSH timeout. The regular collector never requests device
configuration.

Logical addresses are not copied to physical parents. Explicit abbreviated
Junos networks, such as `192.0.2/24`, expand without inventing a prefix. Addresses
whose prefixes remain unknown are retained in `unprefixed_addresses`. Physical
link MTU and logical address-family MTU stay separate. Repeated interface names
and indexes retain RE context. Shared MACs and descriptions do not establish
aggregation membership.

VLAN IDs can repeat in different instances: conflicting names or member lists
remain in nested `observations`, without an invented common value. Forwarding
wildcards remain `reported_mac: '*'`; they are not host MAC identities. RE
product models are not written into CPU silicon model fields.

Canonical values and `sources.netconf.patch` are typed nested objects. The
existing `sources.netconf.raw` envelope preserves safe original RPC trees,
including namespaced XML attributes, as typed JSON-pointer leaves. Selected
field origins and branch coverage retain actual observation timestamps. Static
counters, temperature, utilization, DOM and uptime values are snapshots; they
do not populate virtual `live` properties.

`tests/test_netconf_inventory.py` replays anonymized XML from both supplied
archives: seven captures covering five switches and three Junos release lines.
It exercises acquisition, normalized projection, graph publication, source
patch retention, failed-RPC refreshes and public Cypher selections. The files
are offline examples and are never imported into a running resident graph.
