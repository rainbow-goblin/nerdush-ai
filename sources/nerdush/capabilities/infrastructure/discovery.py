"""Explicit read-only discovery over configured networks; immutable V2 publication."""

import asyncio
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import uuid

from nerdush.contracts.base import canonical_json, digest, strict_json
from .hardware import sanitize_hardware_facts
from .nmap_parser import NmapParser
from .protocols import Asset, process, parse_xml
from .topology_graph import build_canonical_graph
from .probes import ServiceProbes


@dataclass(frozen=True)
class Network:
    id: str
    cidr: str
    dns_servers: tuple[str, ...] = ()

    def __post_init__(self):
        if not re.fullmatch('[A-Za-z0-9_.-]+', self.id) or ipaddress.ip_network(self.cidr).version != 4:
            raise ValueError('invalid_discovery_network')
        for server in self.dns_servers:
            if ipaddress.ip_address(server).version != 4:
                raise ValueError('invalid_discovery_resolver')


@dataclass(frozen=True)
class DiscoveryPolicy:
    enabled: bool = False
    networks: tuple[Network, ...] = ()
    fping_binary: str = 'fping'
    nmap_enabled: bool = True
    nmap_binary: str = 'nmap'
    nmap_reverse_dns: bool = True
    nmap_dns_servers: tuple[str, ...] = ()
    refresh_seconds: int = 604800
    fping_ttl: int = 1209600
    fast_ttl: int = 1209600
    deep_ttl: int = 1209600
    fping_timeout_ms: int = 2000
    fping_process_seconds: int = 300
    nmap_process_seconds: int = 1800
    fast_ports: int = 1000
    udp_ports: int = 50
    batch_size: int = 32
    concurrency: int = 4
    collect_hardware: bool = True
    service_probes: bool = False
    retired_dns_zones: tuple[str, ...] = ()
    nvdct_path: str = ''

    def __post_init__(self):
        if any(type(getattr(self,key)) is not bool for key in
               ('enabled','nmap_enabled','nmap_reverse_dns','collect_hardware','service_probes')):
            raise ValueError('invalid_discovery_switch')
        if (not self.fping_binary or not self.nmap_binary
                or any(char.isspace() for char in self.fping_binary + self.nmap_binary)):
            raise ValueError('invalid_discovery_binary')
        for server in self.nmap_dns_servers:
            if ipaddress.ip_address(server).version != 4:
                raise ValueError('invalid_discovery_resolver')
        for key in ('refresh_seconds','fping_ttl','fast_ttl','deep_ttl','fping_timeout_ms',
                    'fping_process_seconds','nmap_process_seconds','fast_ports','batch_size','concurrency'):
            if type(getattr(self,key)) is not int or getattr(self,key) <= 0:
                raise ValueError('invalid_discovery_bound')
        if not 0 <= self.udp_ports <= 65535 or self.fast_ports > 65535 or len({n.id for n in self.networks}) != len(self.networks):
            raise ValueError('invalid_discovery_ports_or_ids')
        if self.nvdct_path and not Path(self.nvdct_path).is_absolute():
            raise ValueError('explicit_nvdct_path_required')


class NetworkDiscovery:
    def __init__(self, store, policy, *, execute=process, clock=lambda:datetime.now(timezone.utc)):
        self.store, self.policy, self.execute, self.clock = store, policy, execute, clock
        self.lock = asyncio.Lock()

    async def scan(self, tenant, *, network_id='', stage='fast', force=False):
        self.store.check(tenant)
        if stage not in {'fping','fast','deep'}:
            raise ValueError('discovery_stage_unknown')
        selected = [n for n in self.policy.networks if not network_id or n.id == network_id]
        if not selected:
            raise ValueError('discovery_network_not_configured')
        async with self.lock:
            networks = [await self._network(tenant,n,stage,force) for n in selected]
        return {'source':'configured_network_discovery','stage':stage,'networks':networks}

    async def _network(self, tenant, network, stage, force):
        now, spec = self.clock(), digest([asdict(network),asdict(self.policy)])
        key = 'fping:' + spec
        live = None if force else self.store.cached(tenant,key,now,self.policy.fping_ttl)
        if live is None:
            wire = await self.execute([self.policy.fping_binary,'-4','-a','-A','-r','0','-t',str(self.policy.fping_timeout_ms),'-g',network.cidr],
                timeout=self.policy.fping_process_seconds, allowed_codes=(0,1))
            addresses = set()
            for line in wire.splitlines():
                address = ipaddress.ip_address(line.strip())
                if address not in ipaddress.ip_network(network.cidr):
                    raise ValueError('discovery_returned_unrequested_address')
                addresses.add(str(address))
            live = {'addresses':sorted(addresses,key=ipaddress.ip_address),'observed_at':now.isoformat(),'stdout':wire}
            self.store.observe(tenant,key,live,now)
        if stage == 'fping':
            return {'network_id':network.id,'cidr':network.cidr,**live,'host_count':len(live['addresses'])}
        if not self.policy.nmap_enabled:
            raise ValueError('nmap_discovery_disabled')
        protocols = ('fast',) if stage == 'fast' else ('tcp','udp') if self.policy.udp_ports else ('tcp',)
        records = {}
        for protocol in protocols:
            ttl = self.policy.fast_ttl if protocol == 'fast' else self.policy.deep_ttl
            cached, missing = {}, []
            for ip in live['addresses']:
                value = None if force else self.store.cached(tenant,f'nmap:{spec}:{protocol}:{ip}',now,ttl)
                if value is None:
                    missing.append(ip)
                else:
                    cached[ip] = value
            for offset in range(0,len(missing),self.policy.batch_size):
                batch = missing[offset:offset+self.policy.batch_size]
                resolvers = network.dns_servers or self.policy.nmap_dns_servers
                args = [self.policy.nmap_binary,'-Pn',
                        '-R' if self.policy.nmap_reverse_dns else '-n']
                if self.policy.nmap_reverse_dns and resolvers:
                    args += ['--dns-servers',','.join(resolvers)]
                if protocol == 'fast':
                    args += ['-sS','--top-ports',str(self.policy.fast_ports),'--open','--reason','-T4']
                elif protocol == 'tcp':
                    args += ['-sS','-p-','-sV','--version-light','-O','--osscan-limit','--max-os-tries','1','--traceroute','--open','--reason','-T3']
                    args += ['--script-timeout','30s','--script','ssl-cert,ssh-hostkey,http-title,smb-os-discovery,rdp-ntlm-info,http-ntlm-info']
                else:
                    args += ['-sU','--top-ports',str(self.policy.udp_ports),'-sV','--version-light','--open','--reason','-T3']
                args += ['--max-retries','1','-oX','-','-iL','-']
                wire = await self.execute(args,data=('\n'.join(batch)+'\n').encode('ascii'),timeout=self.policy.nmap_process_seconds)
                # Nmap emits this harmless declaration; arbitrary DTD/entities remain forbidden.
                root = parse_xml(wire.replace('<!DOCTYPE nmaprun>',''))
                parsed = NmapParser._parse_nmap_xml(root)
                if root.tag != 'nmaprun' or any(row['ip'] not in batch for row in parsed) or len({r['ip'] for r in parsed}) != len(parsed):
                    raise ValueError('nmap_identity_mismatch')
                by_ip = {row['ip']:row for row in parsed}
                observation = self.store.observe(tenant,'nmap-wire:'+spec,{'xml':wire,'addresses':batch,'protocol':protocol},now)
                for ip in batch:
                    value = {'row':by_ip.get(ip,NmapParser._empty_nmap_row(ip)), 'observed_at':now.isoformat(),
                        'status':'reported' if ip in by_ip else 'not_reported', 'wire_digest':observation}
                    self.store.observe(tenant,f'nmap:{spec}:{protocol}:{ip}',value,now)
                    cached[ip] = value
            records[protocol] = cached
        hosts = []
        for ip in live['addresses']:
            observations = {p:records.get(p,{}).get(ip) or self.store.cached(tenant,f'nmap:{spec}:{p}:{ip}',now,
                self.policy.fast_ttl if p=='fast' else self.policy.deep_ttl) for p in ('fast','tcp','udp')}
            tcp, udp = (observations[p]['row'] if observations[p] else None for p in ('tcp','udp'))
            deep = dict(tcp or udp or {})
            if tcp and udp:
                deep['ports'] = NmapParser._merge_ports(tcp['ports'],udp['ports'])
            row = NmapParser._merge_fast_deep_rows(ip,observations['fast']['row'] if observations['fast'] else None,deep or None)
            hosts.append({**row,'observations':observations})
        wires = sorted({value['wire_digest'] for host in hosts for value in host['observations'].values() if value})
        return {'network_id':network.id,'cidr':network.cidr,'hosts':hosts,'host_count':len(hosts),'fping':live,
            'raw_scans':[{'digest':wire,**self.store.observation(tenant,'nmap-wire:'+spec,wire)} for wire in wires]}


class AnsibleFacts:
    """Fixed setup module against already authorized inventory, no arbitrary playbook."""
    def __init__(self, *, execute=process, environment=None, binary='ansible',
            timeout_seconds=300, forks=10,
            gather_subset=('all', '!facter', '!ohai')):
        self.execute, self.environment = execute, environment if environment is not None else os.environ
        self.binary, self.timeout_seconds, self.forks = binary, timeout_seconds, forks
        self.gather_subset = tuple(gather_subset)

    async def read(self, asset):
        if asset.platform != 'linux' or not asset.address or not asset.ssh_user:
            raise ValueError('ansible_inventory_identity_missing')
        import shlex
        host_key_args = ('-o StrictHostKeyChecking=yes -o UserKnownHostsFile=' +
                         shlex.quote(asset.known_hosts) if asset.known_hosts else
                         '-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/dev/null')
        variables = {'ansible_host':asset.address, 'ansible_user':asset.ssh_user, 'ansible_port':asset.ssh_port,
            'ansible_ssh_common_args':' '.join(item for item in
                (host_key_args, asset.ssh_common_args) if item)}
        if asset.private_key:
            variables['ansible_ssh_private_key_file'] = asset.private_key
        password = asset.password or self.environment.get(asset.password_env, '')
        password_name = asset.password_env or 'NERDUSH_RESOLVED_ANSIBLE_PASSWORD'
        if asset.password or asset.password_env:
            if not password:
                raise ValueError('ansible_password_not_configured')
            variables['ansible_password'] = "{{ lookup('ansible.builtin.env', '" + password_name + "') }}"
            variables['ansible_ssh_password_mechanism'] = 'ssh_askpass'
        with TemporaryDirectory(prefix='nerdush-facts-') as directory:
            root = Path(directory)
            inventory = root/'inventory.json'
            inventory.write_text(canonical_json({'all':{'hosts':{asset.name:variables}}}),encoding='utf-8')
            environment = {**os.environ, **self.environment,
                'ANSIBLE_HOST_KEY_CHECKING':'True'}
            if password:
                environment[password_name] = password
            await self.execute([self.binary,asset.name,'-i',str(inventory),
                '-f',str(self.forks),'-m','ansible.builtin.setup',
                '-a','gather_subset=' + ','.join(self.gather_subset),
                '--tree',str(root/'facts')],timeout=self.timeout_seconds,
                env=environment)
            value = strict_json((root/'facts'/asset.name).read_text(encoding='utf-8'))
            if value.get('failed') or value.get('unreachable') or not isinstance(value.get('ansible_facts'),dict):
                raise ValueError('ansible_facts_unavailable')
            return sanitize_hardware_facts(value['ansible_facts'])


class InventoryRefresh:
    def __init__(self, domain, store, policy, *, network=None, facts=None, probes=None, clock=lambda:datetime.now(timezone.utc)):
        self.domain, self.store, self.policy, self.clock = domain, store, policy, clock
        self.network = network or NetworkDiscovery(store,policy,clock=clock)
        self.facts = facts or AnsibleFacts()
        self.probes = probes or ServiceProbes(snmp=domain.snmp)
        self.lock = asyncio.Lock()

    async def refresh(self, tenant, *, force=False, hardware=True):
        self.store.check(tenant)
        async with self.lock:
            now, run_id, previous = self.clock(), uuid.uuid4().hex, self.store.current(tenant)
            self.store.observe(tenant,'refresh:'+run_id,{'state':'running'},now)
            try:
                # Missing/failed authority never publishes a replacement generation.
                checkmk = await self.domain.checkmk.inventory()
                known = self.domain.assets
                assets = tuple(replace(known[h['name']],groups=tuple(h.get('groups',()))) if h['name'] in known else
                    Asset(h['name'], address=h.get('address') or '', groups=tuple(h.get('groups',()))) for h in checkmk['hosts'])
                errors, network, nvdct = [], None, None
                if self.policy.networks:
                    try:
                        network = await self.network.scan(tenant,force=force,stage='fast')
                    except (ValueError,OSError,TimeoutError):
                        errors.append({'source':'network','code':'collection_failed'})
                if self.policy.nvdct_path:
                    try:
                        nvdct = strict_json(Path(self.policy.nvdct_path).read_text(encoding='utf-8'))
                        if not isinstance(nvdct,dict):
                            raise ValueError('nvdct_not_object')
                    except (ValueError,OSError):
                        errors.append({'source':'nvdct','code':'collection_failed'})
                pfconfigs, facts, raw = {}, {}, {}
                semaphore = asyncio.Semaphore(self.policy.concurrency)
                async def collect(asset):
                    async with semaphore:
                        if not hardware or not self.policy.collect_hardware or asset.platform == 'checkmk':
                            return asset
                        try:
                            if asset.platform == 'linux':
                                collected = await self.facts.read(asset)
                                facts[asset.name] = collected
                            elif asset.platform == 'junos':
                                replies = [await self.domain.ssh.read(asset,section) for section in ('system','chassis','interfaces','lldp')]
                                raw[asset.name] = replies
                                collected = {k:v for reply in replies for k,v in reply['facts'].items()}
                                facts[asset.name] = collected
                            else:
                                reply = await self.domain.ssh.read(asset,'config')
                                raw[asset.name] = reply
                                pfconfigs[asset.name] = reply['projection']
                                return asset
                            return replace(asset,hardware=canonical_json(sanitize_hardware_facts(collected)),observed_at=now.isoformat())
                        except (ValueError,OSError,TimeoutError):
                            errors.append({'source':asset.platform,'host':asset.name,'code':'collection_failed'})
                            return asset  # Keep dated last-known hardware, never relabel it current.
                updated = tuple(await asyncio.gather(*(collect(a) for a in assets)))
                updated = tuple(replace(a,hardware=canonical_json(sanitize_hardware_facts(json.loads(a.hardware)))) for a in updated)
                probe_results = {}
                if self.policy.service_probes:
                    preliminary = build_canonical_graph(checkmk=checkmk,nmap=network)
                    allowed_addresses = {a.address for a in known.values() if a.address}
                    async def probe(node):
                        address = node.get('attributes',{}).get('address')
                        if node['type'] != 'host' or not address:
                            return
                        ip = ipaddress.ip_address(address)
                        if address not in allowed_addresses and not any(ip in ipaddress.ip_network(n.cidr) for n in self.policy.networks):
                            return
                        async with semaphore:
                            probe_results[node['name']] = await self.probes.read(address)
                    await asyncio.gather(*(probe(n) for n in preliminary['nodes']))
                for asset in updated:
                    if asset.observed_at:
                        facts[asset.name] = sanitize_hardware_facts(json.loads(asset.hardware))
                graph = build_canonical_graph(checkmk=checkmk,nmap=network,nvdct=nvdct,ansible_facts=facts,
                    inventory_hosts={a.name:{'ansible_host':a.address} for a in updated},pfsense_configs=pfconfigs,service_probes=probe_results,
                    source_status={'checkmk':{'state':'completed'},'errors':errors})
                snapshot = {'tenant_id':tenant,'observed_at':now.isoformat(),'run_id':run_id,
                    'status':'partial' if errors else 'completed','graph':graph,
                    'assets':[_snapshot_asset(a) for a in updated],
                    'checkmk':checkmk,'network':network,'nvdct':nvdct,'raw':raw,'probes':probe_results,'errors':errors}
                self.store.publish(tenant,snapshot,expected=previous)
                self.domain.replace_assets(updated)
                self.store.observe(tenant,'refresh:'+run_id,{'state':snapshot['status'],'generation':graph['generation']},self.clock())
                return snapshot
            except BaseException as error:
                self.store.observe(tenant,'refresh:'+run_id,{'state':'cancelled' if isinstance(error,asyncio.CancelledError) else 'failed'},self.clock())
                raise

    async def run(self, stop):
        while not stop.is_set():
            latest = self.store.read(self.domain.tenant_id)
            age = (self.clock()-datetime.fromisoformat(latest['observed_at'])).total_seconds() if latest else self.policy.refresh_seconds
            if age >= self.policy.refresh_seconds:
                try:
                    await self.refresh(self.domain.tenant_id)
                except (ValueError,OSError,TimeoutError):
                    pass  # Durable failed run; no successful generation or authority change.
                delay = self.policy.refresh_seconds
            else:
                delay = self.policy.refresh_seconds-age
            try:
                await asyncio.wait_for(stop.wait(),delay)
            except TimeoutError:
                pass

def _snapshot_asset(asset):
    """Persist observations and public identity, never connection credentials."""
    return {
        'name': asset.name,
        'aliases': list(asset.aliases),
        'address': asset.address,
        'platform': asset.platform,
        'groups': list(asset.groups),
        'hardware': asset.hardware,
        'observed_at': asset.observed_at,
    }
