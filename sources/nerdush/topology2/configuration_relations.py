"""Derive configuration references without promoting names into asset identity."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import ipaddress


@dataclass(frozen=True, slots=True)
class ConfiguredRelation:
    """A provider-owned operand and all matching registered assets."""
    provider: str
    relation: str
    source_path: str
    address: str
    target_assets: tuple[str, ...] = ()
    target_hosts: tuple[str, ...] = ()
    binding: str = "unresolved"
    name: str = ""
    port: int | None = None
    configuration_status: str = ""
    frontend: str = ""
    condition: str = ""
    listener_address: str = ""
    listener_port: int | None = None
    backend_status: str = ""
    listener_status: str = ""
    source: str = "pfsense_config"
    observed_at: str | None = None


def build_relations(snapshot):
    """Resolve exact operands; passive firewall/NAT/aliases are excluded."""
    from .dns_enrichment import fresh_names
    from .discovery_enrichment import fresh_addresses
    from .records import to_mapping
    providers = [host for host in [*snapshot.hosts.values(), *getattr(snapshot, "monitoring_targets", {}).values()]
                 if 'pfsense_config' in getattr(host, 'sources', {})]
    if not providers:
        return {}, {}
    ips, names = defaultdict(set), defaultdict(set)
    ip_proofs, name_proofs = defaultdict(set), defaultdict(set)
    for asset, host in snapshot.hosts.items():
        for name in [host.name, *host.aliases, *fresh_names(host)]:
            key = name.casefold().rstrip('.')
            names[key].add(asset)
            branch = 'name' if name == host.name else 'dns_names.' + name if name in host.dns_names else 'aliases'
            name_proofs[key].add((host.name, branch))
        addresses = [(host.checkmk_address, 'checkmk_address'),
                     (host.reported_checkmk_address, 'reported_checkmk_address')]
        addresses.extend((address, 'network.discovered_addresses.' + address) for address in fresh_addresses(host))
        addresses.extend((address, f'network.interfaces.{key}.addresses.{address}')
                         for key, interface in host.network.interfaces.items() for address in interface.addresses)
        addresses.extend((vip.address, f'network.virtual_ips.{i}.address')
                         for i, vip in enumerate(host.network.virtual_ips) if vip.address)
        for address, path in addresses:
            try:
                parsed = ipaddress.ip_address(address)
            except (ValueError, TypeError):
                continue
            if parsed.is_unspecified or parsed.is_loopback or parsed.is_multicast:
                continue
            address = str(parsed)
            ips[address].add(asset)
            ip_proofs[address].add((host.name, path))
    result, origins = {}, {}
    for host in providers:
        evidence = host.sources.get('pfsense_config')
        if not evidence:
            continue
        patch = evidence.patch
        prefix = 'sources.pfsense_config.patch.'
        captured_at = evidence.raw.observed_at if evidence.raw else evidence.metadata.observed_at

        def add(relation, path, address, *, name='', port=None, status='',
                frontend='', condition='', listener_address='', listener_port=None, proofs=(), backend_status='', listener_status=''):
            """Keep source paths, original capture time and ambiguous candidates."""
            if not address:
                return
            address = str(address)
            endpoint = address
            if '@' in endpoint:
                endpoint, _, reported_port = endpoint.rpartition('@')
                if reported_port.isdecimal():
                    port = int(reported_port)
            try:
                normalized = str(ipaddress.ip_address(endpoint))
                owners = ips.get(normalized, set())
                target_proofs = ip_proofs.get(normalized, ())
            except ValueError:
                normalized = endpoint.casefold().rstrip('.')
                owners = names.get(normalized, set())
                target_proofs = name_proofs.get(normalized, ())
            key = hashlib.sha256(f'{host.name}|{relation}|{path}|{address}|{port}|{frontend}|{condition}|{listener_address}|{listener_port}'.encode()).hexdigest()
            result[key] = ConfiguredRelation(host.name, relation, path, address,
                tuple(sorted(owners)), tuple(sorted(snapshot.hosts[a].name for a in owners)),
                'unique' if len(owners) == 1 else 'ambiguous' if owners else 'unresolved',
                name, port, status, frontend, condition, listener_address, listener_port,
                backend_status, listener_status, observed_at=captured_at)
            origins[f'semantic.configured_relations.{key}'] = tuple(dict.fromkeys(
                ((host.name, path), *((host.name, p) for p in proofs), *sorted(target_proofs))))

        for key, service in patch.services.items():
            if service.source != 'pfsense_config':
                continue
            base = f'{prefix}services.{key}'
            if service.dns:
                for i, record in enumerate(service.dns.records):
                    add('dns_record', f'{base}.dns.records.{i}', record.value, name=record.name)
                for i, zone in enumerate(service.dns.domain_overrides):
                    add('dns_forward_zone', f'{base}.dns.domain_overrides.{i}', zone.server, name=zone.domain)
            if service.ntp:
                for i, server in enumerate(service.ntp.servers):
                    add('ntp_upstream', f'{base}.ntp.servers.{i}', server)
            if service.proxy:
                proxy = service.proxy
                for i, pool in enumerate(proxy.pools):
                    for j, endpoint in enumerate(pool.servers):
                        add('proxy_backend', f'{base}.proxy.pools.{i}.servers.{j}', endpoint.address,
                            name=pool.name, port=endpoint.port, status=endpoint.status or '')
                for i, frontend in enumerate(proxy.frontends):
                    for j, endpoint in enumerate(frontend.listeners):
                        add('proxy_listener', f'{base}.proxy.frontends.{i}.listeners.{j}', endpoint.address,
                            name=frontend.name, port=endpoint.port, status=frontend.status or '')
                frontends, pools = defaultdict(list), defaultdict(list)
                for i, frontend in enumerate(proxy.frontends):
                    frontends[frontend.name].append((i, frontend))
                for i, pool in enumerate(proxy.pools):
                    pools[pool.name].append((i, pool))
                for i, frontend in enumerate(proxy.frontends):
                    parent, seen = frontend, set()
                    while parent.secondary and parent.name not in seen:
                        seen.add(parent.name)
                        matches = frontends.get(parent.primary_frontend, [])
                        if len(matches) != 1:
                            parent = None
                            break
                        parent = matches[0][1]
                    if parent is None or parent.secondary:
                        continue
                    routes = [(frontend.default_pool, '')] if frontend.default_pool else []
                    routes.extend((a.backend, a.condition or '') for a in frontend.actions
                                  if a.action == 'use_backend' and a.backend)
                    for pool_name, condition in routes:
                        matches = pools.get(pool_name, [])
                        if len(matches) != 1:
                            continue
                        pool_index, pool = matches[0]
                        for j, endpoint in enumerate(pool.servers):
                            for listener in parent.listeners:
                                add('proxy_route', f'{base}.proxy.frontends.{i}', endpoint.address,
                                    name=pool_name, port=endpoint.port, frontend=frontend.name,
                                    condition=condition, listener_address=listener.address or '', listener_port=listener.port,
                                    status=frontend.status or '', backend_status=endpoint.status or '', listener_status=parent.status or '',
                                    proofs=(f'{base}.proxy.pools.{pool_index}.servers.{j}',))
                for i, resolver in enumerate(proxy.resolvers):
                    add('proxy_resolver', f'{base}.proxy.resolvers.{i}', resolver.address,
                        name=resolver.name, port=resolver.port)
        network = patch.network
        for i, server in enumerate(network.dns_servers if network else ()):
            add('dns_upstream', f'{prefix}network.dns_servers.{i}', server)
        ha = to_mapping(network.high_availability) if network and network.high_availability else {}
        for field in ('pfsync_peer', 'config_sync_peer'):
            add('ha_peer', f'{prefix}network.high_availability.{field}', ha.get(field), name=field,
                status='disabled' if field == 'pfsync_peer' and ha.get('pfsync_enabled') is False else '')
    return result, origins
