"""Associate retained discovery observations with existing, monitored assets."""
from __future__ import annotations

from collections import defaultdict
import asyncio
import logging
import time

from nerdush.dns_resolution import consistent_forward, epoch_time, normalize_target

logger = logging.getLogger(__name__)
SOURCE = "network_discovery"
BRANCH = "network.discovered_addresses"


def fresh_addresses(host, *, now=None):
    """Discovery cache validity is observation validity, never a DNS RR TTL."""
    now = time.time() if now is None else now
    branch = host.resolution.branches.get(BRANCH)
    if not branch:
        return []
    return [address for address in host.network.discovered_addresses
            if (origin := branch.origins.get(address)) and origin.observed_at
            and origin.freshness_max_age_seconds is not None
            and epoch_time(origin.observed_at) + origin.freshness_max_age_seconds > now]


def reported_address(host, address, connection_address=None):
    """An expired discovery observation cannot hide independent inventory evidence."""
    return (address in {host.checkmk_address, host.reported_checkmk_address, connection_address}
            or any(address in interface.addresses for interface in host.network.interfaces.values()))


def attach_address(host, address, names, origin):
    from .records import DiscoveredAddress, ResolutionBranch, SourceOrigin, from_mapping
    previous = host.network.discovered_addresses.get(address)
    names = sorted(set(names) | set(previous.dns_names if previous else ()))
    host.network.discovered_addresses[address] = from_mapping(DiscoveredAddress, {"dns_names": names})
    branch = host.resolution.branches.setdefault(BRANCH, ResolutionBranch(origins={}))
    branch.origins[address] = from_mapping(SourceOrigin, origin)


def hostnames(row):
    values = [row.get("hostname"), *(value.get("name") for value in row.get("hostnames", [])
                                    if isinstance(value, dict))]
    result = set()
    for value in values:
        if not value:
            continue
        try:
            result.add(normalize_target(value))
        except ValueError:
            continue
    return result


async def enrich_cached(snapshot, discovery, declaration, *, monitored_names, resolver=None, rebuild_indexes=True):
    """Read Redis only; fping/nmap acquisition stays in the restored staged pipeline."""
    if not discovery.settings.enabled or not discovery.settings.nmap_enabled or not discovery.settings.networks:
        return
    from .extensions import capture
    from .merge import reindex
    from .records import SourceEvidence, from_mapping, to_mapping
    try:
        entries = await discovery.cached_observations()
    except Exception as exc:
        snapshot.source_failures[SOURCE] = f"discovery_cache_read_failed:{type(exc).__name__}"
        return
    grouped = defaultdict(list)
    from nerdush.address_policy import allowed
    for entry in entries:
        if not allowed(entry["ip"], declaration.ipv6_enabled):
            continue
        grouped[entry["ip"]].append(entry)
    eligible = {asset for asset, host in snapshot.hosts.items() if host.name in monitored_names}
    exact_names = defaultdict(set)
    for asset in eligible:
        host = snapshot.hosts[asset]
        for name in [host.name, *(host.aliases or ())]:
            exact_names[name.casefold().rstrip(".")].add(asset)

    # Name-only discovery matches need fresh, consistent forward evidence.
    questions = sorted({name for rows in grouped.values() for entry in rows
                        for name in hostnames(entry["row"]) if name in exact_names})
    answers, lookups = {}, {}
    if (questions and resolver is not None and resolver.settings.enabled
            and resolver.settings.enrich_topology):
        try:
            resolved = await resolver.resolve(questions, bulk=True)
            answers, lookups = resolved["names"], resolved["lookups"]
        except ValueError:
            pass
    proofs = {}
    assigned, ambiguous, skipped = defaultdict(list), [], 0
    for address, rows in grouped.items():
        names = set().union(*(hostnames(entry["row"]) for entry in rows))
        candidates = []
        ip_assets = set(snapshot.by_ip.get(address, ()))
        if ip_assets:
            candidates.append(ip_assets)
        for entry in rows:
            mac = str(entry["row"].get("mac", "")).casefold()
            if mac and (assets := snapshot.by_mac.get(mac)):
                candidates.append(set(assets))
        has_locator_evidence = bool(candidates)
        for name in names:
            known = exact_names.get(name, set())
            if not known:
                continue
            answer = answers.get(name, {})
            if has_locator_evidence or (resolver is not None and consistent_forward(answer, resolver.servers)
                              and address in answer.get("addresses", [])):
                candidates.append(set(known))
        owners = set().union(*candidates) if candidates else set()
        if len(owners) != 1:
            if owners:
                ambiguous.append(f"{address}:{','.join(sorted(owners))}")
            else:
                skipped += 1
            continue
        asset = next(iter(owners))
        if asset not in eligible:
            skipped += 1
            continue
        if not has_locator_evidence:
            keys = {key for name in names if asset in exact_names.get(name, ())
                    and consistent_forward(answers.get(name, {}), resolver.servers)
                    and address in answers[name]["addresses"] for key in answers[name]["lookup_keys"]}
            proofs[address] = {key: lookups[key] for key in keys}
        assigned[asset].extend(rows)

    for asset, rows in assigned.items():
        host = snapshot.hosts[asset]
        objects, coverage = {}, {}
        origins = {}
        for address in sorted({entry["ip"] for entry in rows}):
            evidence = [entry for entry in rows if entry["ip"] == address]
            observed = min(entry["scanned_at"] for entry in evidence)
            expires = max(entry["expires_at"] for entry in evidence)
            contributors = [{"source": SOURCE, "observed_at": entry["scanned_at"],
                "attempted_at": entry["scanned_at"], "state": "ok",
                "freshness_max_age_seconds": max(0, epoch_time(entry["expires_at"]) - epoch_time(entry["scanned_at"]))}
                for entry in evidence]
            if proof := proofs.get(address):
                from .dns_enrichment import lookup_origin
                from .records import DnsLookup
                # Name-only association depends on DNS as well as the scan.
                # Its locator must expire when either supporting input expires.
                records = {key: from_mapping(DnsLookup, value) for key, value in proof.items()}
                snapshot.dns_lookups.update(records)
                observed = min(observed, *(value.observed_at for value in records.values()))
                expires = min(expires, *(value.expires_at for value in records.values()))
                contributors.extend(lookup_origin(value) for value in records.values())
            origin = {"source": SOURCE, "observed_at": observed, "attempted_at": observed,
                "state": "ok", "freshness_max_age_seconds": max(0, epoch_time(expires) - epoch_time(observed)),
                "contributors": contributors}
            names = set().union(*(hostnames(entry["row"]) for entry in evidence))
            attach_address(host, address, names, origin)
            origins[address] = origin
        for entry in rows:
            key = f"{entry['network_id']}/{entry['stage']}/{entry['ip']}"
            payload = {"network_id": entry["network_id"], "cidr": entry["cidr"],
                       "stage": entry["stage"], "ip": entry["ip"], "dns_servers": entry["dns_servers"],
                       "scanned_at": entry["scanned_at"], "expires_at": entry["expires_at"],
                       "cache_ttl_seconds": entry["cache_ttl_seconds"], "row": entry["row"]}
            if entry["ip"] in proofs:
                payload["association_dns_lookup_keys"] = sorted(proofs[entry["ip"]])
            captured = capture(SOURCE, {key: payload}, declaration, entry["scanned_at"],
                standard={"sources": {SOURCE: {"raw_roots": [key]}}})
            objects.update(captured["objects"])
        observed = min(entry["scanned_at"] for entry in rows)
        attempted = max(entry["scanned_at"] for entry in rows)
        complete = all(obj["complete"] for obj in objects.values())
        coverage[BRANCH] = {"observed_at": observed, "attempted_at": attempted,
            "complete": complete, "state": "ok" if complete else "partial", "issues": [], "origins": origins}
        host.sources[SOURCE] = from_mapping(SourceEvidence, {
            "raw": {"source": SOURCE, "objects": objects, "observed_at": observed,
                    "attempted_at": attempted, "capture_complete": True,
                    "state": "ok" if complete else "partial", "complete": complete},
            "patch": {"network": {"discovered_addresses": {key: to_mapping(value)
                      for key, value in host.network.discovered_addresses.items() if key in origins}}},
            "metadata": {"state": "ok" if complete else "partial", "observed_at": observed,
                         "attempted_at": attempted, "adapter": "NetworkDiscoveryService"}, "coverage": coverage})
    if ambiguous:
        snapshot.source_failures[SOURCE] = "ambiguous_asset_association:" + ";".join(ambiguous)
    if assigned:
        await asyncio.to_thread(reindex, snapshot, declaration, references_only=not rebuild_indexes)
    logger.info("TOPOLOGY2 discovery associated_assets=%s associated_ips=%s ambiguous=%s skipped_unmatched=%s",
                len(assigned), sum(len({entry['ip'] for entry in rows}) for rows in assigned.values()),
                len(ambiguous), skipped)
