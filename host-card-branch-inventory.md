# Host card — full branch inventory

**Purpose:** material for confirming the 15–20 branches Andrey actually looks
at during host triage (P2.1). Sections 1–6 are enumerated directly from
`nerdush/topology/card.py` as of baseline 0.9.75 — code only, nothing
inferred from a live sample. Sections 7–8 add two further audits run this
session: every tool in the codebase cross-checked against whether its data
has a branch (§7), and every field actually present in stored Redis
documents cross-checked against what `card.py` reads out of them (§8) —
both against real data, not just code.

**Source of truth for live numbers, going forward:** `build_host_passport()`
already computes `card["completeness"]`, which includes
`unimplemented_branches`: a sorted list of the *exact dotted path* of every
`not_implemented` branch on a given host. The ad-hoc counting script used in
this session (`scripts/check_host_cards_by_group.py`) re-implemented a
coarser version of the same count by hand. For any future live check, reading
`card["completeness"]` directly is more precise and requires no extra code.

---

## 1. What a branch is

Every branch carries one of four states (module docstring, `card.py:1-15`):

| State | Meaning |
|---|---|
| `value` | The fact is stored, with source and confirmation time. |
| `fetch` | The value is volatile; the branch names the tool(s) that can answer it live. |
| `not_applicable` | The branch is meaningless on this platform, with a stated reason. |
| `not_implemented` | The branch is meaningful and the data exists somewhere, but no collector reaches it yet. |

An empty value is not allowed by design — a missing branch always states why
it is missing, so "how complete is this card" is a count, not an impression.

---

## 2. Branches common to every host, regardless of platform

### 2.1 `identity` — 13 branches, always present

| Branch | Source when present | `not_applicable` when | `not_implemented` when |
|---|---|---|---|
| `canonical_name` | Check_MK (`checkmk`) | — | — (always a `value` branch) |
| `product_uuid` | `ansible_setup` | platform not reached by Ansible (junos/snmp/windows/pfsense) | fact absent from stored document |
| `product_serial` | `ansible_setup` | same | same |
| `board_serial` | `ansible_setup` | same | same |
| `chassis_serial` | `ansible_setup` | same | same |
| `machine_id` | `ansible_setup` | same | same |
| `ssh_host_key_rsa_public` | `ansible_setup` | same | same |
| `ssh_host_key_ecdsa_public` | `ansible_setup` | same | same |
| `ssh_host_key_ed25519_public` | `ansible_setup` | same | same |
| `fqdn` | `ansible_setup` | same | same |
| `hostname` | `ansible_setup` | same | same |
| `nodename` | `ansible_setup` | same | same |
| `net_serialnum` | `openssh_netconf` | host is not a NETCONF device | — (never `not_implemented`; only `value` or `not_applicable`) |
| `aliases` | `graph` | — | — (always a `value` branch, a list; each entry carries its own `valid`/`reason` for retired-zone membership) |

`product_uuid` is the identity anchor the project treats as authoritative
(63 distinct, zero false joins per earlier verification) — `machine_id` and
SSH host keys are known to be cloned across images and must not be used for
identity decisions.

### 2.2 `facts` — dynamic, one branch per stored Ansible fact

Not a fixed list: one `value` branch per key in the stored hardware document,
after excluding account/bookkeeping facts (`_ACCOUNT_FACTS`,
`_COLLECTION_FACTS` — user/group ids, shell, `ansible_env`,
`ansible_date_time`, `gather_subset`, etc.). If no hardware document exists at
all, the whole section becomes one `not_applicable` (non-Ansible platform) or
`not_implemented` (Ansible-reachable platform with nothing stored) branch.

### 2.3 `services` — 1 top-level branch, dynamic list inside

One `value` branch holding the full Check_MK service list for the host. Each
service entry inside carries two sub-branches of its own:

| Branch | `value` when | `not_implemented` when |
|---|---|---|
| `plugin_output` | stored snapshot has the column | snapshot predates it — rerun discovery |
| `last_state_change` | present in the snapshot | absent from the snapshot |

If there is no stored Check_MK document at all, the whole section is one
`not_implemented` branch.

### 2.4 `volatile` — 20 branches on every platform, before platform-specific additions

15 branches map directly to a known Check_MK service prefix
(`_VOLATILE_BY_SERVICE`); each becomes `fetch` (via `get_host_context`, plus a
live-diagnostic candidate on shell platforms for the first three) if the
matching service exists, otherwise `not_applicable`:

`cpu_utilization` · `cpu_load` · `memory_usage` · `filesystem_usage` ·
`disk_io` · `interface_traffic` · `zfs_pools` · `zfs_arc` ·
`proxmox_storage` · `raid` · `temperature` · `ipmi` · `uptime` · `ntp` ·
`nfs_mounts`

5 more, common to every platform:

| Branch | Condition |
|---|---|
| `logs` | `fetch` only on shell platforms (linux); `not_implemented` elsewhere |
| `diagnostics` | `fetch` only on shell platforms; `not_implemented` elsewhere |
| `zfs_datasets` | `fetch` only on shell platforms; `not_applicable` on non-Ansible platforms; `not_implemented` on Ansible-reachable-but-non-shell platforms (this is the FreeBSD gap already tracked) |
| `topology` | always `fetch` (graph subgraph) |
| `path_probe` | always `fetch` (network probe) |

**`_SHELL_PLATFORMS = {"linux"}` — FreeBSD is not in this set.** This is why
`logs`/`diagnostics`/`zfs_datasets` are `not_implemented` on FreeBSD even
though a FreeBSD box can genuinely run a shell and OpenZFS — the collector
only recognizes Linux as shell-reachable.

### 2.5 `capabilities` — 4 branches, always present

| Branch | State |
|---|---|
| `snmp` | `value` if probed, else `not_implemented` |
| `checkmk_agent` | `value` if probed, else `not_implemented` |
| `netconf` | `value` if probed, else `not_implemented` |
| `ssh` | **always `not_implemented`, unconditionally, on every platform** — reachability is never probed, despite being the primary access method for linux and freebsd. This is the one universal gap already confirmed across all four platforms live-inspected earlier. |

### 2.6 `management` — 4 branches, always `value`

`criticality` · `monitored` · `unaccounted` · `checkmk_groups` — these are
always populated from the graph/Check_MK, never volatile or platform-gated.

### 2.7 `collection` — metadata plus two dynamic sub-sections

`sources`, `confirmed_at`, `collector_warnings` are plain metadata, not
counted as branches. `about_the_collection` holds one `value` branch per
`_COLLECTION_FACTS` key actually present. `excluded` holds one
`not_applicable` branch per `_ACCOUNT_FACTS` key actually present (these are
properties of the collecting account, not the machine).

---

## 3. Platform-specific additions to `volatile`

Declared in `_platform_live_branches()`. **Only three platforms get any
branches here at all: linux, junos, pfsense.** FreeBSD, Windows, SNMP-only
devices, and unclassified hosts get *none* — their `volatile` section is
exactly the 20 common branches above, no more. This is a real, previously
unstated gap: it is not only that FreeBSD lacks a ZFS-dataset collector, it
has no platform-specific branch declarations of any kind in the code.

### 3.1 linux — 24 additional branches

`system_summary` · `hardware_live` · `network_interfaces` ·
`storage_summary` · `logs_system_lines` (5 fixed)

`linux_diagnostic_{name}` for each of 13 diagnostics: `cpu`, `memory`,
`pressure`, `cgroups`, `network_stack`, `sockets`, `firewall`, `conntrack`,
`services`, `timers`, `virtualization`, `lldp`, `checkmk_agent`

`zfs_{view}` for each of 6 views: `summary`, `datasets`, `properties`,
`pool_properties`, `snapshots`, `performance`

### 3.2 junos — 30 additional branches

`system_summary` · `hardware_live` · `network_interfaces` (3 fixed)

`junos_diagnostic_{name}` for each of 16 diagnostics: `alarms`,
`environment`, `routing_engine`, `storage`, `interface_optics`, `lldp`,
`lacp`, `bgp_summary`, `bgp_neighbor`, `ospf_neighbors`, `isis_adjacencies`,
`route`, `route_summary`, `arp`, `mac_table`, `vlans`

`junos_config_{hierarchy}` for each of 11 hierarchies: `chassis`,
`ethernet-switching-options`, `interfaces`, `policy-options`, `protocols`,
`routing-instances`, `routing-options`, `snmp`, `switch-options`, `system`,
`vlans`

### 3.3 pfsense — 16 additional branches

`pfsense_config_{section}` for each of 16 sections: `summary`, `system`,
`interfaces`, `gateways`, `static_routes`, `virtual_ips`, `high_availability`,
`dns`, `ntp`, `haproxy`, `firewall`, `nat`, `aliases`, `packages`,
`certificates`, `dependencies`

### 3.4 freebsd, windows, snmp, unclassified — 0 additional branches

No `elif family == "..."` branch exists for these in
`_platform_live_branches()`. Their entire live-collection surface is the 20
common `volatile` branches from §2.4.

---

## 4. Fixed-structure branch count by platform

Counts below are the **fixed, always-present** branches (identity +
volatile + capabilities + management): 13 + 20 + 4 + 4 = 41, plus each
platform's additions. `facts`, `services`, `about_the_collection`, and
`excluded` are excluded here because their size varies per host.

| Platform | Fixed branches | Of which platform-specific |
|---|---|---|
| junos | 71 | 30 |
| linux | 65 | 24 |
| pfsense | 57 | 16 |
| freebsd / windows / snmp / unclassified | 41 | 0 |

This lines up with the live sample taken this session: junos hosts
(`ex4550-01`, `junos-310`) and linux hosts consistently showed the highest
raw branch totals, pfsense mid-range, and windows/freebsd the lowest — the
fixed-structure gap above is the majority of that difference, independent of
how many dynamic facts/services any specific host happens to report.

---

## 5. Known gaps, already tracked — not new findings

- `capabilities.ssh` — always `not_implemented`, every platform, unconditionally.
- FreeBSD `zfs_datasets` — `not_implemented` (shell-only gate excludes it), even though `zfs_pools`/`zfs_arc` work fine via Check_MK on the same host.
- pfSense has no live-state collector for interface counters, DHCP leases,
  or gateway RTT — only `get_pfsense_config` (static file read) (P3.1).
  **Reformulated below (§8.4): this is narrower than originally scoped.**
  CARP/HA sync state and a config hash already exist in Redis on the graph
  node, unused by any branch — they are not the live master/backup role P3.1
  asked for, but they are closer to it than "nothing exists" implied.

## 6. New in this document, not previously stated explicitly

- FreeBSD, Windows, SNMP-only, and unclassified hosts get **zero**
  platform-specific `volatile` branches — not a narrower version of the
  linux/junos/pfsense treatment, but no treatment at all in
  `_platform_live_branches()`.
- `card["completeness"]["unimplemented_branches"]` already exists and gives
  exact dotted paths for every gap on a real card — use it directly for any
  future live audit instead of re-deriving counts by hand.
- `services` entries carry their own `state` key holding the raw Check_MK
  service state (OK/WARN/CRIT/etc.), separate from the branch-state `state`
  key used everywhere else in the card. The two are never confusable in
  practice (Check_MK states aren't spelled `value`/`fetch`/`not_applicable`/
  `not_implemented`), but it is worth knowing the key is overloaded for two
  different meanings depending on where in the tree you are.

---

## 7. Tools with no branch in the card — audited, not assumed

The card references 16 tools by name. The codebase has 60+ async tool
functions; ~41 of those are plausible per-host data sources (excluding
graph-node plumbing, conversation/incident memory, and web search). Every
one was individually classified, not waved through by category:

| Classification | Count | Examples |
|---|---|---|
| Already referenced in the card | 16 | `get_linux_diagnostics`, `get_junos_diagnostics`, `get_pfsense_config`, `run_network_probe`, ... |
| Fleet/group-scoped by design — not a single-host concern | 13 | `get_monitoring_summary`, `get_unaccounted_hosts`, `discover_network_hosts`, `get_group_problems`, `get_critical_services`, `get_problem_services`, `get_network_inventory`, `search_infrastructure_inventory`, ... |
| Alternate access to data the card already has — not new data | 4 | `query_hardware_inventory`, `get_topology_asset`, `query_infrastructure`, `run_network_diagnostics` (confirmed: a public wrapper dispatching to the already-referenced `run_network_probe`/`discover_network_hosts` — not a separate implementation) |
| Runtime plumbing, not a data source | 1 | `read_evidence_parts` (pages evidence already fetched within one turn) |
| Overlaps existing branches by design | 1 | `inspect_infrastructure` (the on-demand puller for the same `volatile` concepts) |
| **Genuine gap — a host-scoped concept with no branch anywhere** | **5** | see below |

16 + 13 + 4 + 1 + 1 + 5 = 40, matching the ~41 candidate count.

### The five genuine gaps

1. **`get_service_context`** — per-service metrics, check attempts,
   acknowledgment, and downtime. The card's `services` entries carry only
   `description/state/hard_state/check_command/groups/labels/plugin_output/
   last_state_change` — none of this richer detail exists in any branch.
2. **`get_recent_state_changes`** — a state-change *history*. The card only
   ever shows the current state plus one `last_state_change` timestamp; no
   branch represents a timeline.
3. **`get_topology_blast_radius`** — reverse causal-dependency traversal.
   The `volatile.topology` branch is a flat, one-hop subgraph snapshot; blast
   radius is a distinct concept, not a deeper version of the same one.
4. **`get_host_details`** — its own docstring calls it "a typed placeholder:
   it returns a not_implemented reminder until a cached platform collector
   is added." Two of its sections, `processes` and `events`, do not exist
   anywhere else in the system either — not stubbed, not branched, nothing.
   This tool looks like the intended eventual answer to §3.4 (FreeBSD/
   Windows/SNMP/unclassified getting zero platform-specific branches), but
   it is not built yet.
5. **`volatile.path_probe` under-uses its own tool.** `run_network_probe`
   supports seven probe modes (`ping`, `mtr`, `tracepath`, `tcp`, `http`,
   `tls`, `dns`); the branch's fetch instruction hardcodes `probe="ping"`
   only. Not a missing integration — an existing one used at a fraction of
   its real capability.

## 8. Raw Redis field audit — what's stored but never read

Sections 1–7 were derived from code. This section is derived from live
data: every field actually present in the stored graph-node attributes,
hardware document, and Check_MK service document for a sample host per
platform, checked against exactly what `card.py` reads out of each. Most
unused fields turned out to be document provenance (`schema`, `generation`,
`observed_at`, `source`, `collector_host(s)`, `count`, `host`,
`host_name`) — the card already computes its own equivalents, so this is
expected duplication, not lost data. Four findings are not:

### 8.1 `attributes.address` / `attributes.addresses` — IP addresses, 100% populated, absent from the card entirely

No branch in `identity` or anywhere else surfaces a host's IP. Confirmed
non-trivial on multi-homed hosts: `ex4550-01` (junos) carries seven
addresses, `bc1` (freebsd) carries three.

### 8.2 `attributes.inventory_counts` — a pre-computed rollup, zero exposure

`{"interfaces": N, "lldp_neighbors": N, "chassis_components": N,
"storage_devices": N}` — already computed, cheap, currently invisible.
`ex4550-01` shows 79 interfaces and 25 LLDP neighbors this way.

### 8.3 `hardware_document.summary` — likely the highest-value finding here

A pre-built, clean overview (`system_vendor`, `product_name`, `board_*`,
`bios_*`, `processor_models/cores/vcpus`, `memory_mb`, `fact_count`) sitting
right next to the raw `facts` dict the card already reads — but the card
never reads `summary` itself, and instead spreads the same information
across dozens of individual `facts.*` branches. `fact_count` alone is a
ready-made completeness signal that doesn't exist as a branch today.

### 8.4 `attributes.pfsense.high_availability` — reformulates P3.1, confirmed on `pf01`

```json
{"pfsync_enabled": true, "pfsync_peer": "192.168.75.235",
 "config_sync_peer": "192.168.75.235",
 "synchronized_sections": ["aliases", "nat", "rules", ...]}
```

Plus a `config_sha256` at the same level. P3.1 was scoped as "no live state
exists at all, needs a new SNMP/Check_MK collector for CARP status." That
premise is partly wrong: HA sync configuration and a config-change hash
already exist in Redis, on the graph node, unread by any branch. This is
not the live master/backup *role* P3.1 originally asked for (`pfsync_enabled`
is configuration, not current role), but the gap is narrower than the
original wording implied.

### 8.5 Lower-confidence, needs one more look before acting on it

- **`attributes.identity`** — a second, independent copy of the same
  identity facts the card's own `identity` section builds
  (`uuid`/`serial`/`board_serial`/`chassis_serial`/`machine_id`/
  `host_keys`), sourced separately from the graph node rather than from
  `_facts()`. On `bc1` this copy has `board_serial`/`serial` populated. If
  the card's own `not_implemented` identity branches for FreeBSD are
  ever `not_implemented` specifically because `_facts()` didn't carry that
  field, this attribute might already hold a usable fallback value with no
  new collector needed — worth checking directly against `bc1`'s live card
  before proposing a fix.
- **`attributes.nmap._conflicts`** — present on `bc1` only, in this sample:
  two different DNS names (`bc1.evogrid.internal` / `bc1.evogene.secure`)
  resolving to the same host. Possibly related to the existing alias-
  validity mechanism (`identity.aliases[].valid`) already in the card —
  not confirmed to be the same underlying signal, worth a separate look if
  pursued.
- **`attributes.ansible`** and **`attributes.macs`** — `ansible`
  (`ansible_host`, `ansible_python_interpreter`, ...) is collector
  connection metadata, the same category as the already-excluded
  `_ACCOUNT_FACTS` — low priority. `macs` duplicates part of what
  `attributes.identity.macs` and the hardware document's own facts already
  carry in some form; worth folding into whichever identity fix is chosen
  for §8.5's first point rather than treating as separate.

---

## 9. What this document does not answer

This is the *maximum possible* branch surface — every branch the code can
ever produce. It says nothing about which of these ~40-70 fixed branches (per
platform) plus the variable facts/services actually matter during real
investigation. That confirmation — the 15–20 branches Andrey actually looks
at — is the open item this document exists to support, not replace.

---

## 10. Priority summary, for a quick scan

**Cheap, data already exists, just needs a branch (§8):**
`address`/`addresses`, `inventory_counts`, `hardware_document.summary`
(with `fact_count` as a free completeness signal).

**Needs a decision, possibly cheap (§8.5):** `attributes.identity` as a
fallback source for FreeBSD/junos identity gaps — check against a live
card first, may need no new collector at all.

**Real capability gaps, need actual collector/tool work (§7):**
`get_service_context` detail, state-change history, blast-radius traversal,
`get_host_details`'s `processes`/`events` (currently unimplemented anywhere).

**Cheap correction, not new work (§7.5):** let `path_probe` use more of
`run_network_probe`'s seven modes instead of hardcoding `ping`.

**Changes existing backlog wording, doesn't close it (§8.4):** P3.1 —
pfSense HA *config* sync state exists in Redis already; the live
master/backup *role* P3.1 asked for still does not.
