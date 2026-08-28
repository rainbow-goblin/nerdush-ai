# Network discovery, topology and runtime Ansible inventory

Nerdush builds one enriched infrastructure graph from several read-only sources.
Check_MK is authoritative for canonical host names, live monitoring tools and
the `production`/`unmonitored` criticality. fping/nmap, SNMP, Check_MK Agent probes,
NVDCT/LLDP, the Git Ansible inventory and safe Ansible facts enrich those hosts
with IP, MAC, ports, interfaces, OS/hardware and structural links.

A host found outside Check_MK is retained and marked:

```json
{"criticality": "unmonitored", "unaccounted": true}
```

Check_MK parents are stored as `reachability_parent`, LLDP as `connected_to`.
Neither is treated as proof of causality or included in blast-radius traversal.

## Paths and safety

- Git baseline inventory: `/opt/nerdush/bot/recipes/hosts` (configurable).
- Generated runtime inventory: exactly `/opt/nerdush/ansible-hosts`.
- Temporary write: `/opt/nerdush/.ansible-hosts.new`.
- Lock file: `/opt/nerdush/.ansible-hosts.lock`.
- `/opt/nerdush` must be the persistent host-backed deployment directory, so
  rebuilding or recreating the application container does not remove inventory.
- The generated file is mode `0600`, contains no password/token/vault variables
  or Nerdush topology metadata. Host lines contain only allow-listed Ansible
  connection variables, are validated by `ansible-inventory --list`, and are
  then atomically replaced. Logical Check_MK hosts without a connectable address
  (`0.0.0.0`, `::` or empty) remain in topology but are excluded from runtime
  Ansible inventory and facts collection. Baseline-only entries are not promoted
  to Ansible targets; they provide connection overrides only to hosts evidenced
  by Check_MK or network discovery.
- Git remains pull-only on the monitoring server; discovery never changes or
  pushes the Git inventory.
- If Check_MK is unavailable, no new canonical topology is published.
- The fixed Ansible facts job uses `ansible.builtin.setup` in check mode. It does
  not accept arbitrary modules, shell commands or user-supplied extra variables.
  The runtime inventory and facts job contain only hosts explicitly identified
  as Linux by Check_MK labels/groups, nmap OS data or `AgentOS: linux` from a
  valid Check_MK Agent response. Windows, FreeBSD, Junos, storage, printers,
  management controllers and unknown device types remain in topology but are
  not sent to the Linux `setup` module.
- Every real Check_MK/nmap target is independently probed with SNMP v2c and
  Check_MK Agent, regardless of OS or device type. SNMP reads `sysDescr.0` and
  `sysObjectID.0`; the default community is configurable as
  `topology.snmp_community` and defaults to `public`. SNMP uses the asynchronous
  PySNMP API. The agent probe opens a native asyncio TCP connection to port 6556.
  No `snmpget` or `curl` subprocesses are created. Only availability, byte count,
  section names and AgentOS are retained; raw agent output is not stored.
  The container still includes the Net-SNMP CLI and curl for manual diagnostics;
  their presence does not change the native Python probe backend.
- `topology.ansible_config_path` selects the repository `ansible.cfg` explicitly.
  The SSH key remains configured by `private_key_file` in that file.
- When `topology.ansible_vault_vars_path` and
  `topology.ansible_vault_password_file` are configured, the fixed facts
  playbook loads the vaulted variables file. SSH can therefore try the key and
  then `ansible_password` from Vault when password authentication is needed.
- `topology.ansible_ssh_password_mechanism` controls how the native OpenSSH
  connection receives that password. The default is `ssh_askpass`, available
  in `ansible-core` 2.19 and newer; no `sshpass` package is required.
- `topology.ansible_ssh_common_args` is passed only to the Ansible SSH
  connection used for Linux facts.
- Juniper devices identified by discovery are added to `juniper_netconf` only
  when TCP port 830 is confirmed open. They use the IP address as
  `ansible_host`, the configurable `topology.juniper_netconf_user` (default
  `nerdush-netconf`), and the key at
  `topology.juniper_netconf_private_key_file`. Linux facts remain limited to
  the `linux` inventory group. Junos discovery uses the system OpenSSH binary
  and sends five fixed read-only RPCs in one NETCONF session per device:
  `get-system-information`, `get-chassis-inventory`, terse
  `get-interface-information`, `get-lldp-neighbors-information` and
  `get-system-uptime-information`. The canonical graph retains system/model/
  version/serial identity, bounded hardware inventory, physical and logical
  interfaces, addresses, link state, LLDP neighbors and uptime. Interfaces are
  normalized as dedicated nodes and LLDP links as non-causal `connected_to`
  edges; their full arrays are not duplicated inside host facts. Raw XML is not
  persisted.
  `topology.juniper_netconf_discovery_concurrency` separately caps simultaneous
  device sessions; its default is four. `topology.juniper_netconf_ssh_common_args`
  enables legacy `ssh-rsa` user-key signatures for old Junos releases, while
  `topology.juniper_netconf_timeout_seconds` bounds each device session.
  Full-run status reports the hybrid backend plus separate
  `linux_hosts_ok`, `junos_hosts_targeted`, `junos_hosts_ok` and
  `junos_failures` counters.
- Before each new run, Nerdush removes only abandoned `queued`/`running`
  discovery records and their observations. A heartbeat prevents cleanup of a
  live worker. The configured lock, heartbeat and log settings are
  `topology.discovery_lock_ttl_seconds`,
  `topology.discovery_heartbeat_ttl_seconds` and
  `topology.discovery_log_path`.

## First run after deployment

Verify the code and installed commands:

```bash
docker exec nerdush-ai python3 -c \
  'import nerdush; print(nerdush.__version__)'
docker exec nerdush-ai ansible-inventory --version
docker exec nerdush-ai ansible-config dump --only-changed
docker exec nerdush-ai dot -V
docker exec nerdush-ai python3 -c 'import pysnmp; print(pysnmp.__version__)'
docker exec nerdush-ai snmpget --version
docker exec nerdush-ai curl --version
```

If the playbook repository is mounted elsewhere, change
`topology.ansible_inventory_baseline`, `topology.ansible_config_path`,
`topology.ansible_vault_vars_path` and
`topology.ansible_vault_password_file` and
`topology.ansible_ssh_password_mechanism` in the deployed `config.yml`. If the
NVDCT file is mounted elsewhere, change `topology.nvdct_path`.

## Run discovery manually

Start a full run in the background. The command immediately returns `run_id`:

```bash
docker exec nerdush-ai python3 -m nerdush.discovery run --mode full
```

Full mode runs Check_MK, fping/nmap fast, NVDCT, service probes and safe Ansible facts, then
validates and publishes the final graph and `/opt/nerdush/ansible-hosts`.

Quick mode runs the same fast network scan but skips Ansible facts:

```bash
docker exec nerdush-ai python3 -m nerdush.discovery run --mode quick
```

Ignore valid fping/nmap TTL caches only for an explicit fast rescan:

```bash
docker exec nerdush-ai python3 -m nerdush.discovery run --mode full --force
```

For foreground execution and complete output:

```bash
docker exec -it nerdush-ai python3 -m nerdush.discovery run --mode full --wait
```

Only one discovery run can be active. A stale lock left by a restart or crashed
worker is detected by its expired heartbeat, then its incomplete run records and
observations are removed before the new run is queued.

## Inspect progress and results

```bash
docker exec nerdush-ai python3 -m nerdush.discovery status
docker exec nerdush-ai python3 -m nerdush.discovery status --run-id RUN_ID
docker exec nerdush-ai python3 -m nerdush.discovery results --run-id latest
docker exec nerdush-ai python3 -m nerdush.discovery errors --run-id latest
docker exec nerdush-ai python3 -m nerdush.discovery hosts
docker exec nerdush-ai python3 -m nerdush.discovery hosts --unaccounted
docker exec nerdush-ai python3 -m nerdush.discovery host node3
docker exec nerdush-ai python3 -m nerdush.discovery diff --previous
```

`hosts` returns every host (up to the explicit 500-host safety bound) as a
normalized `host-summary/v1`. `host NAME` returns a compact one-hop graph.
Large interface, chassis, LLDP, probe-error and conflict branches remain in the
canonical graph and are replaced in these views by counts and typed detail-tool
bookmarks. Administrators can inspect the unprojected records with `--raw`:

```bash
docker exec nerdush-ai python3 -m nerdush.discovery hosts --raw
docker exec nerdush-ai python3 -m nerdush.discovery host node3 --raw
docker exec nerdush-ai python3 -m nerdush.discovery diff --previous --raw
```

Run state is one of `queued`, `running`, `completed`, `partial`, or `failed`.
`status.steps` is updated when Check_MK, network discovery, Ansible facts and
publishing start or complete. Follow worker lifecycle and stage events with:

```bash
docker logs -f nerdush-ai | grep DISCOVERY
```

`partial` means the authoritative graph was published but one enrichment source
failed for some or all hosts; inspect `errors` and per-step status.

## Build inventory only

This guarantees that the single runtime file exists and matches the latest
published topology. If no graph exists, it first performs quick discovery.

```bash
docker exec nerdush-ai python3 -m nerdush.discovery inventory-build
```

To refresh discovery before building it:

```bash
docker exec nerdush-ai python3 -m nerdush.discovery inventory-build --force
```

Validate or inspect the result:

```bash
docker exec nerdush-ai ansible-inventory -i /opt/nerdush/ansible-hosts --graph
docker exec nerdush-ai ansible-inventory -i /opt/nerdush/ansible-hosts --host node3
docker exec nerdush-ai sed -n '1,80p' /opt/nerdush/ansible-hosts
```

Run a playbook manually:

```bash
docker exec -it \
  -e ANSIBLE_CONFIG=/opt/nerdush/bot/recipes/ansible.cfg \
  nerdush-ai ansible-playbook \
  -i /opt/nerdush/ansible-hosts \
  -e @/opt/nerdush/bot/recipes/vars/secrets.yml \
  --vault-password-file /opt/nerdush/bot/recipes/files/vault_pass.txt \
  /opt/nerdush/bot/recipes/playbooks/ntp_reset.yml \
  --limit node3
```

Run `inventory-build` before every manual playbook if discovery may have changed.
Automated Runner integrations must call the same inventory preflight and must
not continue when generation or validation fails.

## Export JSON and SVG

Complete canonical JSON:

```bash
docker exec nerdush-ai python3 -m nerdush.topology export \
  --format json --output /tmp/topology.json
```

Readable filtered SVG views:

```bash
docker exec nerdush-ai python3 -m nerdush.topology export \
  --format svg --view network --output /tmp/topology-network.svg
docker exec nerdush-ai python3 -m nerdush.topology export \
  --format svg --view dependencies --output /tmp/topology-dependencies.svg
docker exec nerdush-ai python3 -m nerdush.topology export \
  --format svg --view unaccounted --output /tmp/topology-unaccounted.svg
docker exec nerdush-ai python3 -m nerdush.topology export \
  --format svg --host node3 --depth 2 --output /tmp/topology-node3.svg
```

Copy files from the container:

```bash
docker cp nerdush-ai:/tmp/topology.json ./topology.json
docker cp nerdush-ai:/tmp/topology-network.svg ./topology-network.svg
```

The full structural graph is intentionally exported as JSON. Check_MK checks are
not duplicated as topology nodes because their only relationship was
`runs_on`; current service state and metrics remain available through the live
Check_MK tools. Discovered network endpoints remain topology service nodes.
Use filtered SVG views for human-readable diagrams.

## Redis layout and tool access

The current generation pointer and versioned graph live under
`nerdush:topology:v1:*`. Each generation has a complete graph document,
individual node/edge documents, and relation-specific adjacency sets. The
pointer changes only after a complete graph validates and is stored. After
publication, every generation outside `retained_generations` is deleted with
all node, edge and adjacency keys; trimming the generation list no longer leaves
orphaned data until the TTL expires. Source observations use the independent
`observation_ttl_seconds` setting (72 hours by default), while retained graphs
keep the longer `generation_ttl_seconds` safety TTL.

The agent receives bounded tools for asset lookup/search, subgraphs, explicit
causal blast radius, unaccounted hosts and generation differences. It does not
receive arbitrary Redis commands. Starting expensive discovery is intentionally
kept out of ordinary LLM tools and requires an explicit administrator command.
Host lookup, search and subgraph results use the same compact `host-summary/v1`
projection as the CLI. The complete retained structural graph remains available
in Redis and through the administrative `--raw` CLI views.

Compact summaries contain tool bookmarks instead of duplicating volatile detail
inside the structural graph. Linux, Junos and inventory-marked pfSense
bookmarks point to implemented read-only tools. Windows, other FreeBSD and
unknown platforms still use the planned
`get_host_details(host, section)` structured stub, which returns
`status=not_implemented`. This reserves one normalized contract without
pretending that every platform collector already exists.

### pfSense configuration and control-plane dependencies

Put each managed firewall in the authoritative Git inventory under an explicit
`[pfsense]` group. Connection variables follow the same Ansible inventory and
Vault policy as Linux tools, but collection itself uses the system OpenSSH
binary directly:

```ini
[pfsense]
pf01 ansible_host=192.168.75.251 ansible_user=root ansible_private_key_file=/opt/nerdush/bot/recipes/ssh_keys/id_rsa
pf02 ansible_host=192.168.75.235 ansible_user=root ansible_private_key_file=/opt/nerdush/bot/recipes/ssh_keys/id_rsa
```

During full discovery Nerdush runs only the fixed read-only command
`/bin/cat /cf/conf/config.xml`. The XML is capped at 4 MiB and hashed before
parsing. If the SHA-256 digest did not change, the existing normalized snapshot
is reused. Raw XML is never stored or exposed to the model. Passwords, private
keys, certificate bodies, pre-shared secrets and HA sync credentials are not
selected by the parser.

The normalized `pfsense-config/v1` document retains interfaces, gateways,
static routes, CARP VIPs, HA peers, Unbound records and forwards, NTP sources,
HAProxy frontends/pools/backends/resolvers, firewall/NAT summaries and rules,
aliases, package metadata and certificate references. The canonical graph gets
only a compact control-plane projection: pfSense host, DNS service, CARP VIPs,
active HAProxy frontends, pools and their backend dependencies. Large rule and
DNS-record lists remain outside the graph and are fetched selectively with:

```text
get_pfsense_config(host="pf01", section="haproxy")
get_pfsense_config(host="pf01", section="dns", selector="apps.evo")
get_pfsense_config(host="pf01", section="firewall", selector="6443")
```

Configured state is not presented as runtime health. HAProxy backend status,
CARP ownership, gateway latency and DNS/NTP runtime probes remain separate live
evidence sources.

```yaml
topology:
  pfsense_config_enabled: true
  pfsense_config_tools_enabled: true
  pfsense_config_timeout_seconds: 30
  pfsense_config_max_bytes: 4194304
  pfsense_config_concurrency: 2
  pfsense_config_min_interval_seconds: 30
  pfsense_config_lock_ttl_seconds: 45
```

The per-address lock and cooldown apply even to forced refreshes. The lock TTL
must exceed the SSH timeout.

### Read-only Linux `/proc` and `/sys` diagnostic tools

When `topology.linux_proc_tools_enabled` is true, the agent receives:

- `get_linux_system` — hostname, kernel, uptime, load and boot identity;
- `get_linux_hardware` — DMI identity and CPU model/count;
- `get_linux_interfaces` — all interfaces or one exact interface, including
  carrier state and bounded counters;
- `get_linux_storage` — all block devices or one exact device, including
  identity, geometry, counters and mounts;
- `get_linux_diagnostics` — one fixed CPU, memory, PSI, cgroup, network-stack,
  socket, firewall, conntrack, service/timer, virtualization, LLDP, or Check_MK
  agent profile.

The collector uses direct system OpenSSH and does not require Python on the
target. The generated Ansible inventory and Vault are consulted locally only
to resolve the existing host/user/key/password policy. Remote execution does
not use ansible-runner. Every profile is internally constructed, read-only and
without privilege escalation. The model cannot supply a shell command or
arbitrary path. Process environments, arbitrary PID trees, `/proc/cmdline`,
`/proc/sys` writes and sysfs writes are not exposed.

Dynamic results default to a 60-second Redis TTL; hardware uses 600 seconds.
Identical concurrent requests are coalesced, only four hosts may be queried at
once, and each address has a five-second minimum interval between sessions.
Each file is capped at 32 KiB and the normalized response at 20,000 serialized
characters. `force_refresh=true` bypasses the data cache only, never locks or
cooldown.

```yaml
topology:
  linux_proc_tools_enabled: true
  linux_proc_tool_cache_ttl_seconds: 60
  linux_proc_tool_stable_cache_ttl_seconds: 600
  linux_proc_tool_min_interval_seconds: 5
  linux_proc_tool_global_concurrency: 4
  linux_proc_tool_timeout_seconds: 20
  linux_proc_tool_lock_ttl_seconds: 30
  linux_proc_tool_singleflight_wait_seconds: 5
  linux_proc_tool_max_file_bytes: 32768
  linux_proc_tool_max_result_chars: 20000
  linux_ssh_binary: ssh
  linux_ssh_connect_timeout_seconds: 5
  linux_ssh_max_output_bytes: 1048576
```

Linux diagnostics use the system OpenSSH client directly. `ansible-inventory`
is used locally only to resolve the existing generated-inventory host variables,
Vault password and key policy; Ansible does not execute the diagnostic command.
The remote command is selected from a fixed allow-list and never accepts an
arbitrary shell command, path, PID, or privilege escalation request.

Available dynamic profiles include `network_stack`, `sockets`, `firewall`,
`conntrack`, `services`, `timers`, `virtualization`, `lldp`, and
`checkmk_agent`. Detailed interface inspection uses one exact interface and the
fixed `ip`/`ethtool` profiles. Missing programs or permissions remain visible
inside the returned section instead of triggering `sudo`.

The lock TTL must exceed `linux_proc_tool_timeout_seconds` so a second worker
cannot start while the first SSH task may still be running.

### Read-only Junos diagnostic tools

When `topology.juniper_netconf_tools_enabled` is true, the agent also receives:

- `get_junos_system` — system identity and Junos version;
- `get_junos_chassis` — detailed hardware inventory;
- `get_junos_interfaces` — bounded terse interface overview or one exact
  interface in detail;
- `get_junos_diagnostics` — alarms, chassis environment, Routing Engine health,
  storage, interface optics, LLDP, LACP, BGP, OSPF, IS-IS, route summary,
  VLANs, one route/prefix, one ARP entry or one MAC entry;
- `get_junos_committed_config` — one allow-listed top-level hierarchy from the
  committed configuration, with credential-like values redacted.

The service deliberately has no arbitrary RPC/CLI passthrough. Candidate
configuration, edit, load, commit, clear, request and restart operations cannot
be constructed by these tools. Route, ARP and MAC queries require exact bounded
selectors so a model cannot accidentally request a complete large table.

Tool results are cached across chats and workers under
`nerdush:topology:v1:netconf-tools:v1:*`. Stable data (`system`, `chassis` and
committed configuration) defaults to a 3600-second TTL; dynamic diagnostics
default to 120 seconds. An identical concurrent request is coalesced by a
single-flight lock. A distributed per-address lock, a two-second minimum
interval between device sessions and a global concurrency limit of four protect
the switches even when multiple agent requests arrive simultaneously.
`force_refresh=true` bypasses only the data cache; it never bypasses the host
lock or cooldown. Results are bounded to 20,000 serialized characters before
being returned to the model.

The safety controls are configurable:

```yaml
topology:
  juniper_netconf_discovery_concurrency: 4
  juniper_netconf_tools_enabled: true
  juniper_netconf_tool_dynamic_cache_ttl_seconds: 120
  juniper_netconf_tool_stable_cache_ttl_seconds: 3600
  juniper_netconf_tool_min_interval_seconds: 2
  juniper_netconf_tool_global_concurrency: 4
  juniper_netconf_tool_lock_ttl_seconds: 45
  juniper_netconf_tool_singleflight_wait_seconds: 5
  juniper_netconf_tool_max_result_chars: 20000
```

The lock TTL must be greater than `juniper_netconf_timeout_seconds`, preventing
a lock from expiring while its SSH/NETCONF process is still active.
### Bounded network path probes

When `topology.network_probe_tools_enabled` is true, `run_network_probe`
provides `ping`, `mtr`, `tracepath`, `tcp`, `http`, `tls`, and `dns` profiles.
The source is either `monitoring` (the Nerdush container) or one exact Linux
inventory host reached through direct OpenSSH. A target IP must belong to a
configured `network_discovery.networks` CIDR. Hostnames must be exact inventory
names or use an allowed DNS suffix, and every resolved address must remain in a
configured CIDR. TCP ports are restricted by
`topology.network_probe_allowed_ports`.

Results have a short Redis TTL. Single-flight, a per-route cooldown and global
concurrency limit protect both the source host and target; `force_refresh` does
not bypass those controls. These tools do not perform packet capture or retain
incident history.

```yaml
topology:
  network_probe_tools_enabled: true
  network_probe_cache_ttl_seconds: 15
  network_probe_min_interval_seconds: 2
  network_probe_global_concurrency: 8
  network_probe_timeout_seconds: 15
  network_probe_lock_ttl_seconds: 25
  network_probe_allowed_ports: [22, 53, 80, 443, 830, 6556]
  network_probe_allowed_dns_suffixes: [evogrid.internal, evogene.secure]
```
