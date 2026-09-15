# Host card — full branch inventory

**Purpose:** material for confirming the 15–20 branches Andrey actually looks
at during host triage (P2.1). Every branch listed here is enumerated directly
from `nerdush/topology/card.py` as of baseline 0.9.75 — nothing here is
inferred from a live sample or from memory of an earlier session.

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
- pfSense has no live-state collector — only `get_pfsense_config` (static file read); no CARP master status, live interface counters, or DHCP leases (P3.1).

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

## 7. What this document does not answer

This is the *maximum possible* branch surface — every branch the code can
ever produce. It says nothing about which of these ~40-70 fixed branches (per
platform) plus the variable facts/services actually matter during real
investigation. That confirmation — the 15–20 branches Andrey actually looks
at — is the open item this document exists to support, not replace.
