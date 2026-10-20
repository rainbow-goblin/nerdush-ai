"""Serialize a navigation overview of one published topology2 generation.

This is a projection of existing semantic records, not another identity or
relationship resolver. Complete records and current observations remain behind
query_infrastructure. No collector or Live property is evaluated here.
"""

from __future__ import annotations

import ipaddress
import json
from collections import defaultdict


def _table(columns, rows):
    """Sort losslessly and omit only trailing unknown cells, never rows."""
    rows = sorted(rows, key=lambda row: json.dumps(row, ensure_ascii=False, sort_keys=True))
    for row in rows:
        while row and row[-1] is None:
            row.pop()
    return {"columns": columns.split(), "rows": rows}


def overview(resident) -> dict:
    """Use canonical assets and the generation's already resolved semantic view."""
    snapshot = resident.snapshot
    indexes = snapshot.indexes
    semantic = indexes.semantic if indexes is not None else None
    if semantic is None:
        # Unindexed compatibility fixtures still use the production projection.
        from .semantic import build_semantic_indexes
        semantic = build_semantic_indexes(snapshot)
    view = semantic.view
    addresses = defaultdict(set)
    for address, assets in snapshot.by_ip.items():
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if parsed.version == 4 and not (parsed.is_unspecified or parsed.is_loopback):
            for asset in assets:
                addresses[asset].add(str(parsed))
    mounts = defaultdict(set)
    for mount in view.nfs_mounts.values():
        key = (mount.source, mount.authority, mount.authority_type, mount.source_path, mount.source_host, mount.mount)
        mounts[key].add(mount.host)
    subnets = defaultdict(set)
    for item in view.subnets.values():
        if ":" not in item.address:
            subnets[item.cidr, item.source].add(item.host)
    sources = []
    profiles = {}
    observed_times = set()
    for host in [*snapshot.hosts.values(), *snapshot.monitoring_targets.values()]:
        for name, source in host.sources.items():
            metadata = source.metadata
            coverage = {path: {"state": value.state, "complete": value.complete}
                        for path, value in source.coverage.items()}
            profile = json.dumps(coverage, sort_keys=True, separators=(",", ":"))
            profiles[profile] = coverage
            observed_times.update(value for value in (metadata.observed_at, metadata.attempted_at) if value)
            sources.append([host.name, name, metadata.state, metadata.observed_at,
                            metadata.attempted_at, profile])
    observed_times.update(item.observed_at for item in view.configured_relations.values() if item.observed_at)
    times = sorted(observed_times)
    time_index = {value: index for index, value in enumerate(times)}
    profile_keys = sorted(profiles)
    profile_index = {value: index for index, value in enumerate(profile_keys)}
    for row in sources:
        row[3], row[4], row[5] = time_index.get(row[3]), time_index.get(row[4]), profile_index[row[5]]
    return {
        "metadata": {
            "format": "nerdush-topology-overview-v1",
            "generation": resident.generation,
            "collected_at": resident.collected_at,
            "scope": "Published static observations; not current monitoring state.",
            "limitations": "Intentionally incomplete navigation map. Null/empty values mean unknown; absence is not proof of absence. LLDP resolution identifies a reported peer, not a verified physical link. Query details and freshness through query_infrastructure.",
            "source_failures": dict(snapshot.source_failures),
            "indexed_fields": "observed_at_index/attempted_at_index refer to observation_times; coverage_profile refers to coverage_profiles. These are zero-based indexes. Null means unknown, never the collection time.",
        },
        "observation_times": times,
        "coverage_profiles": [profiles[key] for key in profile_keys],
        "hosts": _table("asset host aliases platform machine_type device_type primary_address ipv4_addresses checkmk_parents", [
            [asset, host.name, sorted(host.aliases), host.platform, host.machine_type,
             host.device_type, host.checkmk_address or host.reported_checkmk_address,
             sorted(addresses[asset]), sorted(host.checkmk_parents)]
            for asset, host in snapshot.hosts.items()]),
        "monitoring_targets": _table("name address", [
            [target.name, target.reported_checkmk_address] for target in snapshot.monitoring_targets.values()]),
        "placements": _table("guest hypervisor provider confidence", [
            [item.guest, item.hypervisor, item.provider, item.confidence]
            for item in view.placements.values()]),
        "lldp_observations": _table("local_host local_port remote_host reported_system remote_port management_address identity_resolved", [
            [item.local_host, item.local_port, item.remote_host, item.reported_system,
             item.remote_port, item.management_address, item.resolved]
            for item in view.links.values()]),
        "nfs_mounts": _table("reported_source authority authority_type remote_path resolved_host local_mount clients", [
            [*key, sorted(clients)] for key, clients in mounts.items()]),
        "nfs_exports": _table("host path", [[item.host, item.path] for item in view.nfs_exports.values()]),
        "subnet_memberships": _table("cidr source hosts", [[cidr, source, sorted(hosts)]
            for (cidr, source), hosts in subnets.items()]),
        "configured_dependencies": _table("provider relation address target_hosts binding name port observed_at_index", [
            [item.provider, item.relation, item.address, list(item.target_hosts),
             item.binding, item.name, item.port, time_index.get(item.observed_at)]
            for item in view.configured_relations.values() if item.relation != "dns_record"]),
        "source_coverage": _table("host source acquisition_state observed_at_index attempted_at_index coverage_profile", sources),
    }
