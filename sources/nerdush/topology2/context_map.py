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
    from .source_views import owner_key

    addresses = defaultdict(set)
    for address, assets in snapshot.by_ip.items():
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if parsed.version == 4 and not (parsed.is_unspecified or parsed.is_loopback):
            for asset in assets:
                addresses[asset].add(str(parsed))
    host_table = _table("asset host aliases platform machine_type device_type primary_address ipv4_addresses checkmk_parents", [
        [asset, host.name, sorted(host.aliases), host.platform, host.machine_type,
         host.device_type, host.checkmk_address or host.reported_checkmk_address,
         sorted(addresses[asset]), sorted(host.checkmk_parents)]
        for asset, host in snapshot.hosts.items()])
    target_table = _table("name address key", [
        [target.name, target.reported_checkmk_address, key]
        for key, target in snapshot.monitoring_targets.items()])
    owner_rows = {row[0]: f"h:{i}" for i, row in enumerate(host_table["rows"])}
    owner_rows.update({f"monitoring_targets:{row[2]}": f"m:{i}" for i, row in enumerate(target_table["rows"])})

    def owner(collection, key, field=""):
        path = f"semantic.{collection}.{key}" + ("." + field if field else "")
        return owner_rows.get(owner_key(snapshot, semantic.owners.get(path)))

    def members(records):
        pairs = sorted(((name, key) for key, name in records.items()), key=lambda pair: (pair[0], pair[1] or ""))
        return [[name for name, _ in pairs], [key for _, key in pairs]]

    mounts = defaultdict(dict)
    for item_key, mount in view.nfs_mounts.items():
        key = (mount.source, mount.authority, mount.authority_type, mount.source_path, mount.source_host, mount.mount)
        mounts[key][owner("nfs_mounts", item_key)] = mount.host
    subnets = defaultdict(dict)
    for key, item in view.subnets.items():
        if ":" not in item.address:
            subnets[item.network_domain_id, item.network_id, item.cidr, item.source][owner("subnets", key)] = item.host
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
                            metadata.attempted_at, profile, owner_rows.get(owner_key(snapshot, host))])
    observed_times.update(item.observed_at for item in view.configured_relations.values() if item.observed_at)
    times = sorted(observed_times)
    time_index = {value: index for index, value in enumerate(times)}
    profile_keys = sorted(profiles)
    profile_index = {value: index for index, value in enumerate(profile_keys)}
    for row in sources:
        row[3], row[4], row[5] = time_index.get(row[3]), time_index.get(row[4]), profile_index[row[5]]
    return {
        "native_domains": {
            "gcp": {"projects": len(snapshot.gcp.projects), "resources": len(snapshot.gcp.resources),
                    "acquisition_state": snapshot.gcp.acquisition.state},
            "kubernetes": {"clusters": len(snapshot.kubernetes.clusters),
                "objects": sum(len(cluster.objects) for cluster in snapshot.kubernetes.clusters.values()),
                "acquisition_state": snapshot.kubernetes.acquisition.state},
        },
        "metadata": {
            "format": "nerdush-topology-overview-v1",
            "organization_id": getattr(snapshot.organization, "id", None),
            "organization_name": getattr(snapshot.organization, "name", None),
            "network_domain_id": snapshot.network_domain_id,
            "generation": resident.generation,
            "collected_at": resident.collected_at,
            "scope": "Published static observations; not current monitoring state.",
            "limitations": "Intentionally incomplete navigation map. Null/empty values mean unknown; absence is not proof of absence. LLDP resolution identifies a reported peer, not a verified physical link. Query details and freshness through query_infrastructure.",
            "source_failures": dict(snapshot.source_failures),
            "indexed_fields": "observed_at_index/attempted_at_index refer to observation_times; coverage_profile refers to coverage_profiles. Owner values h:N/m:N refer to row N of hosts/monitoring_targets in this map only, not entity references. Member names and owners have corresponding positions. All row indexes are zero-based. Null means unknown, never the collection time.",
        },
        "observation_times": times,
        "coverage_profiles": [profiles[key] for key in profile_keys],
        "hosts": host_table,
        "identity_scopes": _table("path kind records distinct_references", [
            [path, indexes.scopes[path].kind, len(entries), len({ref.token for ref in entries})]
            for path in sorted({path for path, _ in indexes.entities.by_address})
            for entries in [[ref for (scope, _), ref in indexes.entities.by_address.items() if scope == path]]
        ] if indexes is not None and indexes.entities is not None else []),
        "monitoring_targets": target_table,
        "placements": _table("guest hypervisor provider confidence guest_owner hypervisor_owner", [
            [item.guest, item.hypervisor, item.provider, item.confidence,
             owner("placements", key), owner("placements", key, "hypervisor")]
            for key, item in view.placements.items()]),
        "lldp_observations": _table("local_host local_port remote_host reported_system remote_port management_address identity_resolved local_owner remote_owner", [
            [item.local_host, item.local_port, item.remote_host, item.reported_system,
             item.remote_port, item.management_address, item.resolved,
             owner("links", key), owner("links", key, "remote_host")]
            for key, item in view.links.items()]),
        "nfs_mounts": _table("reported_source authority authority_type remote_path resolved_host local_mount clients client_owners", [
            [*key, *members(clients)]
            for key, clients in mounts.items()]),
        "nfs_exports": _table("host path owner", [
            [item.host, item.path, owner("nfs_exports", key)] for key, item in view.nfs_exports.items()]),
        "subnet_memberships": _table("network_domain_id network_id cidr source hosts host_owners", [
            [domain, network_id, cidr, source, *members(hosts)]
            for (domain, network_id, cidr, source), hosts in subnets.items()]),
        "configured_dependencies": _table("provider relation address target_hosts binding name port observed_at_index provider_owner target_owners", [
            [item.provider, item.relation, item.address, [snapshot.hosts[asset].name for asset in assets],
             item.binding, item.name, item.port, time_index.get(item.observed_at),
             owner("configured_relations", key), [owner_rows.get(asset) for asset in assets]]
            for key, item in view.configured_relations.items() if item.relation != "dns_record"
            for assets in [sorted(item.target_assets, key=lambda asset: (snapshot.hosts[asset].name, asset))]]),
        "source_coverage": _table("host source acquisition_state observed_at_index attempted_at_index coverage_profile owner", sources),
    }
