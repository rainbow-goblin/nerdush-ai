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
    source: str = "pfsense_config"
    observed_at: str | None = None


def build_relations(snapshot):
    """Resolve exact operands; passive firewall/NAT/aliases are excluded."""
    from .dns_enrichment import fresh_names
    from .discovery_enrichment import fresh_addresses
    from .records import to_mapping
    ips, names = defaultdict(set), defaultdict(set)
    for asset, host in snapshot.hosts.items():
        for name in [host.name, *host.aliases, *fresh_names(host)]:
            names[name.casefold().rstrip('.')].add(asset)
        addresses = {host.checkmk_address, host.reported_checkmk_address,
            *fresh_addresses(host), *(a for i in host.network.interfaces.values() for a in i.addresses),
            *(v.address for v in host.network.virtual_ips if v.address)}
        for address in addresses:
            try:
                ips[str(ipaddress.ip_address(address))].add(asset)
            except (ValueError, TypeError):
                continue
    result, origins = {}, {}
    for host in [*snapshot.hosts.values(), *snapshot.monitoring_targets.values()]:
        evidence = host.sources.get('pfsense_config')
        if not evidence:
            continue

        def add(relation, path, address, *, name='', port=None, status='',
                frontend='', condition='', listener_address='', listener_port=None, proofs=()):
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
                owners = ips.get(str(ipaddress.ip_address(endpoint)), set())
            except ValueError:
                owners = names.get(endpoint.casefold().rstrip('.'), set())
            key = hashlib.sha256(f'{host.name}|{relation}|{path}|{address}|{port}|{frontend}|{condition}|{listener_address}|{listener_port}'.encode()).hexdigest()
            result[key] = ConfiguredRelation(host.name, relation, path, address,
                tuple(sorted(owners)), tuple(sorted(snapshot.hosts[a].name for a in owners)),
                'unique' if len(owners) == 1 else 'ambiguous' if owners else 'unresolved',
                name, port, status, frontend, condition, listener_address, listener_port,
                observed_at=evidence.metadata.observed_at)
            origins[f'semantic.configured_relations.{key}'] = tuple(dict.fromkeys(
                ((host.name, path), *((host.name, p) for p in proofs))))

        for key, service in host.services.items():
            if service.source != 'pfsense_config':
                continue
            base = f'services.{key}'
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
                                    status=frontend.status or '', proofs=(f'{base}.proxy.pools.{pool_index}.servers.{j}',))
                for i, resolver in enumerate(proxy.resolvers):
                    add('proxy_resolver', f'{base}.proxy.resolvers.{i}', resolver.address,
                        name=resolver.name, port=resolver.port)
        for i, server in enumerate(host.network.dns_servers):
            add('dns_upstream', f'network.dns_servers.{i}', server)
        ha = to_mapping(host.network.high_availability) or {}
        for field in ('pfsync_peer', 'config_sync_peer'):
            add('ha_peer', f'network.high_availability.{field}', ha.get(field), name=field)
    return result, origins
