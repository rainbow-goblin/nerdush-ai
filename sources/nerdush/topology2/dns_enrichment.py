"""Discover DNS references in retained inventory and annotate a staged graph."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import fields, is_dataclass, replace
import logging
import re
import time

from nerdush.dns_resolution import consistent_forward, normalize_target, is_address, epoch_time

logger = logging.getLogger(__name__)
_NAME = re.compile(r"(?<![\w.-])(?:[A-Za-z0-9_][A-Za-z0-9_-]*\.)+[A-Za-z][A-Za-z0-9_-]*(?![\w.-])")
_IP = re.compile(r"(?<![\w.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![\w.])")
_REMOTE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://|//)(?:[^/@\s]+@)?(\[[^\]]+\]|[^/\s:]+)|(?:^|[\s=,])(\[[^\]]+\]|[A-Za-z0-9_.-]+):/")


def candidates(text):
    """DNS-like text is only a question candidate, never an identity conclusion."""
    text = re.sub(r"((?:[A-Za-z][A-Za-z0-9+.-]*://|//))[^/\s@]*@", r"\1", text)
    values = [match[0] for pattern in (_NAME, _IP) for match in pattern.finditer(text)]
    values += [match[1] or match[2] for match in _REMOTE.finditer(text)]
    for value in dict.fromkeys(values):
        try:
            yield normalize_target(value)
        except ValueError:
            continue


def fstab_references(text):
    """Retain only remote authorities; never archive mount options/credentials."""
    result = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        words = line.split()
        if len(words) < 3 or words[2].casefold() not in {"nfs", "nfs4", "cifs", "smbfs"}:
            continue
        for match in _REMOTE.finditer(words[0]):
            try:
                name = normalize_target(match[1] or match[2])
            except ValueError:
                continue
            result.append({"name": name, "source_path": f"/etc/fstab:{number}:source"})
    return result


def mount_authority(source):
    """Read the remote authority of NFS, UNC or URI mount sources."""
    match = _REMOTE.search(source or "")
    value = (match[1] or match[2]) if match else source or ""
    try:
        return normalize_target(value)
    except ValueError:
        return ""


def discover(snapshot, settings):
    references, issues = OrderedDict(), []
    for asset, host in snapshot.hosts.items():
        used, count = 0, 0
        unique_targets, scanned_strings = set(), {}
        domains = list(dict.fromkeys([*settings.search_domains, *(host.network.dns_search or [])]))
        def add(value, path):
            nonlocal count
            try:
                normalized = normalize_target(value)
            except ValueError:
                return
            targets = [normalized]
            if not is_address(normalized) and "." not in normalized:
                for domain in domains:
                    try:
                        targets.append(normalize_target(normalized + "." + domain.strip(".")))
                    except ValueError:
                        continue
            for target in targets:
                if target not in unique_targets and count >= settings.max_references_per_host:
                    return
                entry = {"host_asset": asset, "host_name": host.name, "path": path}
                rows = references.setdefault(target, [])
                if entry not in rows:
                    rows.append(entry)
                    if target not in unique_targets:
                        unique_targets.add(target)
                        count += 1
        add(host.name, "name")
        for alias in host.aliases or ():
            add(alias, "aliases")
        for source, evidence in host.sources.items():
            raw = evidence.raw
            captured_refs = raw.objects.get("ansible_dns_references") if raw else None
            if captured_refs:
                for pointer, value in captured_refs.fields.items():
                    if pointer.endswith("/name") and value.value_type == "str":
                        add(value.text, f"sources.{source}.raw.objects.ansible_dns_references.fields.{pointer}.text")
            captured = raw.objects.get("ansible_dns_reference_issues") if raw else None
            if captured:
                issues.extend(f"dns_reference_acquisition:{host.name}:{value.text}"
                              for value in captured.fields.values() if value.value_type == "str")
        for address in snapshot.ips_by_asset.get(asset, ()):
            add(address, "network.addresses")
        if host.checkmk_address:
            add(host.checkmk_address, "checkmk_address")
        if host.reported_checkmk_address:
            add(host.reported_checkmk_address, "reported_checkmk_address")
        for key, mount in host.storage.mounts.items():
            name = mount_authority(mount.source)
            if name:
                add(name, f"storage.mounts.{key}.source")
            for name in candidates(mount.source or ""):
                add(name, f"storage.mounts.{key}.source")
        visited = set()
        def walk(value, path, depth=0):
            nonlocal used
            if depth > 32 or used >= settings.max_reference_chars_per_host or count >= settings.max_references_per_host:
                return
            if isinstance(value, str):
                if value in scanned_strings:
                    for name in scanned_strings[value]:
                        add(name, path)
                    return
                remaining = settings.max_reference_chars_per_host - used
                used += len(value)
                found = tuple(candidates(value[:remaining]))
                scanned_strings[value] = found
                for name in found:
                    add(name, path)
                return
            if value is None or isinstance(value, (int, float, bool)) or id(value) in visited:
                return
            visited.add(id(value))
            # Passive rule operands cannot generate active DNS/host associations.
            if type(value).__name__ == "Service" and getattr(value, "kind", None) == "firewall":
                return
            if is_dataclass(value):
                items = ((field.name, getattr(value, field.name)) for field in fields(value)
                         if not field.name.startswith("_") and field.name != "resolution"
                         and (field.name != "dns_names" or value is not host))
            elif isinstance(value, dict):
                items = value.items()
            elif isinstance(value, (list, tuple, set, frozenset)):
                items = enumerate(value)
            else:
                return
            for key, child in items:
                if path.startswith("sources.pfsense_config.raw.objects") and str(key) in {"firewall", "nat", "aliases", "projected_services"}:
                    continue
                if path.startswith("sources.pfsense_config.patch.services") and str(key) == "pfsense_config:firewall":
                    continue
                if used >= settings.max_reference_chars_per_host or count >= settings.max_references_per_host:
                    break
                for name in candidates(str(key)):
                    add(name, f"{path}.{key}")
                walk(child, f"{path}.{key}", depth + 1)
        def selected(value, parts, path):
            if not parts:
                walk(value, path)
                return
            if value is None:
                return
            part, *rest = parts
            if part == "*":
                entries = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, (list, tuple)) else ()
                for key, child in entries:
                    selected(child, rest, f"{path}.{key}".strip("."))
            else:
                child = value.get(part) if isinstance(value, dict) else getattr(value, part, None) if is_dataclass(value) and part in {field.name for field in fields(value)} else None
                selected(child, rest, f"{path}.{part}".strip("."))
        # Scan structured endpoint paths, once per selected object. Arbitrary
        # source strings (versions, DIMMs, logs) are not DNS discovery inputs.
        for path in settings.reference_paths:
            selected(host, path.split("."), "")
        for source, evidence in host.sources.items():
            for path in settings.reference_paths:
                selected(evidence.patch, path.split("."), f"sources.{source}.patch")
        if used >= settings.max_reference_chars_per_host or count >= settings.max_references_per_host:
            issues.append(f"dns_reference_limit:{host.name}")
    return references, issues


def fresh_names(host, *, now=None):
    """Only current, non-conflicting DNS bindings can be asset locators."""
    now = time.time() if now is None else now
    names = host.get("dns_names", {}) if isinstance(host, dict) else getattr(host, "dns_names", {})
    return [name for name, record in names.items()
            if (record.get("resolution_status", "resolved") if isinstance(record, dict)
                else getattr(record, "resolution_status", "resolved")) == "resolved"
            and epoch_time(record.get("expires_at") if isinstance(record, dict) else record.expires_at) > now]


def binding_expiry(lookups, addresses):
    """Keep a binding while every address has an independently valid proof.

    A shorter cache TTL from one resolver must not expire a still-valid answer
    from another. Different addresses still need their own positive support.
    CNAME/record TTL limits already apply inside each lookup's expiry.
    """
    expiries = []
    for address in addresses:
        proofs = [value.expires_at for value in lookups if address in value.addresses and value.expires_at]
        if not proofs:
            return None
        expiries.append(max(proofs, key=epoch_time))
    return min(expiries, key=epoch_time) if expiries else None


def reference_is_current(host, value, connection_address=None):
    from .discovery_enrichment import fresh_addresses, reported_address
    if (value in host.network.discovered_addresses and value not in fresh_addresses(host)
            and not reported_address(host, value, connection_address)):
        return False
    dns_names = getattr(host, "dns_names", {})
    if value not in dns_names or value in fresh_names(host):
        return True
    base = [host.asset, host.name, *(host.aliases or ()), connection_address or "", host.reported_checkmk_address or ""]
    base.extend(name for names in reported_address_names(host).values() for name in names)
    return value in {name.strip().casefold().rstrip(".") for name in base}


def lookup_origin(lookup):
    return {"source": "dns", "observed_at": lookup.observed_at,
            "attempted_at": lookup.attempted_at, "state": "ok" if lookup.complete else "partial",
            "freshness_max_age_seconds": max(0, epoch_time(lookup.expires_at) - epoch_time(lookup.observed_at))
            if lookup.observed_at and lookup.expires_at else None}


def compact_bindings(owners, resolutions, *, cancel=None):
    """Share equal DNS operands only for the same uniquely owned name/IP binding.

    TTL, observation time and completeness stay on the independent binding.
    A changed or missing resolution never replaces the previously selected value.
    """
    from .field_references import bind_fields, unbind_fields
    from .indexes import check_cancel
    updated = None
    for asset, host in owners.items():
        check_cancel(cancel)
        bindings = None
        for name, binding in host.dns_names.items():
            target = resolutions.get(name)
            valid = (target is not None and target.target == name and target.status in {'resolved', 'conflict'}
                     and 'dns_name_asset_conflict' not in target.issues
                     and tuple(target.candidate_assets or ()) == (asset,))
            linked = bind_fields(binding, target) if valid else unbind_fields(binding)
            if linked is not binding:
                if bindings is None:
                    bindings = dict(host.dns_names)
                bindings[name] = linked
        if bindings is not None:
            if updated is None:
                updated = dict(owners)
            updated[asset] = replace(host, dns_names=bindings)
    return owners if updated is None else updated


def reported_address_names(host):
    """Source patches retain reported names before DNS decorates canonical IPs."""
    reported = {}
    for evidence in host.sources.values():
        if not evidence.patch or not evidence.patch.network:
            continue
        for interface in evidence.patch.network.interfaces.values():
            for address, record in interface.addresses.items():
                reported.setdefault(address, set()).update(record.dns_names or [])
    return reported


def project_address_names(host, previous=()):
    """Expose the same confirmed bindings on each owned canonical address."""
    from .records import from_mapping, ResolutionBranch, SourceOrigin
    reported = reported_address_names(host)
    interfaces = {}
    for key, interface in host.network.interfaces.items():
        addresses = {}
        for address, record in interface.addresses.items():
            bindings = {name: binding for name, binding in host.dns_names.items()
                        if address in binding.addresses and epoch_time(binding.expires_at) > time.time()}
            names = (set(record.dns_names or []) - set(previous) - set(host.dns_names)) | reported.get(address, set()) | set(bindings)
            addresses[address] = replace(record, dns_names=sorted(names))
            branch = host.resolution.branches.setdefault("network.interfaces", ResolutionBranch(origins={}))
            path = f"{key}.addresses.{address}.dns_names"
            original = branch.origins.get(path)
            inherited = []
            if reported.get(address):
                ancestor = path
                while original is None and ancestor:
                    ancestor = ancestor.rpartition('.')[0]
                    original = branch.origins.get(ancestor)
                if original:
                    inherited = [origin for origin in original.contributors or [original] if origin.source != "dns"]
            if bindings:
                origin = from_mapping(SourceOrigin, {
                    "source": "dns", "observed_at": min(binding.observed_at for binding in bindings.values()),
                    "attempted_at": min(binding.observed_at for binding in bindings.values()),
                    "state": "ok" if all(binding.complete for binding in bindings.values()) else "partial",
                    "freshness_max_age_seconds": max(0, min(epoch_time(binding.expires_at) for binding in bindings.values())
                                                       - min(epoch_time(binding.observed_at) for binding in bindings.values()))})
                branch.origins[path] = replace(origin, contributors=[*inherited, origin]) if inherited else origin
            elif original and original.source == "dns":
                if inherited:
                    branch.origins[path] = replace(inherited[0], contributors=inherited)
                else:
                    branch.origins.pop(path, None)
        interfaces[key] = replace(interface, addresses=addresses)
    host.network = replace(host.network, interfaces=interfaces)


def node_origins(snapshot, path):
    """Resolve original DNS observation times for graph-root DNS records."""
    parts = path.split(".")
    if len(parts) < 2:
        return []
    if parts[0] == "dns_lookups":
        lookup = snapshot.dns_lookups.get(parts[1])
        return [lookup_origin(lookup)] if lookup else []
    if parts[0] == "dns_resolutions":
        # A DNS target can itself contain dots: match a complete stored key.
        entry = next((snapshot.dns_resolutions[key] for key in sorted(snapshot.dns_resolutions, key=len, reverse=True)
                      if path == "dns_resolutions." + key or path.startswith("dns_resolutions." + key + ".")), None)
        return [lookup_origin(snapshot.dns_lookups[key]) for key in entry.lookup_keys
                if key in snapshot.dns_lookups] if entry else []
    return []


async def enrich(snapshot, resolver, declaration, *, rebuild_indexes=True):
    if not resolver.settings.enabled or not resolver.settings.enrich_topology:
        return
    from .records import from_mapping, DnsLookup, DnsResolution, DnsNameBinding, ResolutionBranch, SourceOrigin
    references, issues = await asyncio.to_thread(discover, snapshot, resolver.settings)
    from nerdush.address_policy import allowed
    references = {target: origins for target, origins in references.items()
                  if allowed(target, getattr(resolver, "ipv6", True))}
    if not references:
        return
    try:
        answers = await resolver.resolve(list(references), bulk=True)
    except ValueError as exc:
        snapshot.source_failures["dns"] = str(exc)
        return
    issues += answers["issues"]
    snapshot.dns_lookups.update({key: from_mapping(DnsLookup, value) for key, value in answers["lookups"].items()})
    address_owners = {address: set(assets) for address, assets in snapshot.by_ip.items()}
    # A registered exact name can reveal another IP of the same existing asset.
    # Collect every claim before assigning, so shared names/addresses remain
    # ambiguous independently of resolver or input order.
    from .discovery_enrichment import attach_address
    claims = {}
    for name, item in answers["names"].items():
        assets = set(snapshot.by_name.get(name, ()))
        if len(assets) != 1 or not consistent_forward(item, resolver.servers, getattr(resolver, "forward_types", ("A", "AAAA"))):
            continue
        for address in item.get("addresses", []):
            try:
                normalize_target(address)
            except ValueError:
                continue
            claims.setdefault(address, set()).update(assets)
    for address, assets in claims.items():
        if address in address_owners:
            continue
        address_owners[address] = assets
        if len(assets) != 1:
            continue
        asset = next(iter(assets))
        keys = {key for name, item in answers["names"].items()
                if snapshot.by_name.get(name) == {asset} and address in item.get("addresses", [])
                and consistent_forward(item, resolver.servers, getattr(resolver, "forward_types", ("A", "AAAA"))) for key in item["lookup_keys"]}
        positives = [snapshot.dns_lookups[key] for key in keys if address in snapshot.dns_lookups[key].addresses]
        if not positives:
            continue
        observed = min(value.observed_at for value in positives)
        expires = min(value.expires_at for value in positives)
        attach_address(snapshot.hosts[asset], address, [], {
            "source": "dns", "observed_at": observed, "attempted_at": min(value.attempted_at for value in positives),
            "state": "ok", "freshness_max_age_seconds": max(0, epoch_time(expires) - epoch_time(observed)),
            "contributors": [lookup_origin(value) for value in positives]})
    previous_names = {asset: set(host.dns_names) for asset, host in snapshot.hosts.items()}
    for host in snapshot.hosts.values():
        host.dns_names = {}
    for target in dict.fromkeys([*references, *answers["names"],
                                *(value["query_name"] for value in answers["lookups"].values())]):
        item = answers["names"].get(target, {})
        addresses = item.get("addresses", [target] if is_address(target) else [])
        assets = set().union(*(address_owners.get(address, set()) for address in addresses)) if addresses else set()
        keys = item.get("lookup_keys", [key for key, value in answers["lookups"].items() if value["query_name"] == target])
        expected_types = {"PTR"} if is_address(target) else set(getattr(resolver, "forward_types", ("A", "AAAA")))
        scheduled = {(answers["lookups"][key]["resolver"], answers["lookups"][key]["record_type"]) for key in keys}
        complete = bool(keys) and all(answers["lookups"][key]["complete"] for key in keys)
        complete = complete and {(server, kind) for server in resolver.servers for kind in expected_types} <= scheduled
        uniquely_owned = bool(addresses) and len(assets) == 1 and all(len(address_owners.get(address, ())) == 1 for address in addresses)
        named_assets = set(snapshot.by_name.get(target, ())) if not is_address(target) else set()
        name_conflict = bool(named_assets and assets and named_assets != assets)
        target_issues = list(dict.fromkeys(answers["lookups"][key].get("error") or answers["lookups"][key]["status"]
                            for key in keys if not answers["lookups"][key]["complete"]))
        if not complete and not target_issues:
            target_issues.append("dns_questions_incomplete")
        if name_conflict:
            target_issues.append("dns_name_asset_conflict")
        status = ("conflict" if item.get("conflict") or name_conflict else "ambiguous" if len(assets) > 1
                  else "resolved" if uniquely_owned else "unmatched" if addresses else "negative" if complete else "unavailable")
        snapshot.dns_resolutions[target] = from_mapping(DnsResolution, {
            "target": target, "addresses": addresses, "candidate_assets": sorted(assets),
            "status": status, "lookup_keys": keys, "references": references.get(target, []),
            "complete": complete, "issues": target_issues,
        })
        # A resolver-view disagreement is not an ownership disagreement. Keep
        # positive name/IP observations for an already uniquely owned address,
        # while resolution_status prevents using them as identity aliases.
        if is_address(target) or not uniquely_owned or name_conflict:
            continue
        positive = [snapshot.dns_lookups[key] for key in keys if snapshot.dns_lookups[key].addresses]
        if not positive:
            continue
        observed_at = min(value.observed_at for value in positive)
        expires_at = binding_expiry(positive, addresses)
        if expires_at is None:
            continue
        host = snapshot.hosts[next(iter(assets))]
        for address in addresses:
            discovered = host.network.discovered_addresses.get(address)
            if discovered:
                host.network.discovered_addresses[address] = replace(discovered,
                    dns_names=sorted(set(discovered.dns_names) | {target}))
                from .records import to_mapping
                branch = host.resolution.branches["network.discovered_addresses"]
                original = branch.origins.get(address + ".dns_names") or branch.origins[address]
                source = to_mapping(original)
                contributors = [*(source.get("contributors") or [source]),
                                *(lookup_origin(value) for value in positive)]
                branch.origins[address + ".dns_names"] = from_mapping(SourceOrigin, {
                    **source, "contributors": contributors})
        host.dns_names[target] = from_mapping(DnsNameBinding, {"addresses": addresses, "lookup_keys": keys,
            "observed_at": observed_at, "expires_at": expires_at, "complete": complete,
            "resolution_status": status})
        branch = host.resolution.branches.setdefault("dns_names", ResolutionBranch(origins={}))
        branch.origins[target] = from_mapping(SourceOrigin, {"source": "dns", "observed_at": observed_at,
            "attempted_at": min(value.attempted_at for value in positive), "state": "ok" if complete else "partial",
            "freshness_max_age_seconds": max(0, epoch_time(expires_at) - epoch_time(observed_at))})
    for asset, host in snapshot.hosts.items():
        project_address_names(host, previous_names[asset])
    failures = sum(not value.complete for value in snapshot.dns_lookups.values())
    if issues or failures:
        snapshot.source_failures["dns"] = "; ".join([f"failed_questions={failures}", *issues])
    from .merge import reindex
    await asyncio.to_thread(reindex, snapshot, declaration, references_only=True)
    # Resolve references using the final ambiguity-preserving index. DNS names
    # belong to their address owner, never to the host reporting a mount.
    for host in snapshot.hosts.values():
        for path, mount in host.storage.mounts.items():
            authority = mount_authority(mount.source)
            authority = authority.casefold().rstrip(".") if authority else ""
            names = [authority] if authority else []
            if authority and not is_address(authority) and "." not in authority:
                names += [authority + "." + domain.strip(".").casefold() for domain in
                          [*resolver.settings.search_domains, *(host.network.dns_search or [])]]
            assets = set().union(*(snapshot.by_reference.get(name, set()) for name in names))
            if len(assets) == 1:
                host.storage.mounts[path] = replace(mount, source_host=snapshot.hosts[next(iter(assets))].name)
                # Preserve the source mount observation and DNS binding operands.
                remote = snapshot.hosts[next(iter(assets))]
                bindings = [remote.dns_names[name] for name in names if name in remote.dns_names]
                if bindings:
                    origins = [lookup_origin(snapshot.dns_lookups[key]) for binding in bindings for key in binding.lookup_keys]
                    branch = host.resolution.branches.setdefault("storage.mounts", ResolutionBranch(origins={}))
                    original = branch.origins.get(path + ".source") or branch.origins.get(path)
                    if original:
                        from .records import to_mapping
                        source = to_mapping(original)
                        origins.extend(source.get("contributors") or [source])
                    branch.origins[path + ".source_host"] = from_mapping(SourceOrigin, {
                        **origins[0], "contributors": origins})
    if rebuild_indexes:
        await asyncio.to_thread(reindex, snapshot, declaration)
    from collections import Counter, defaultdict
    resolver_counts, failure_domains = defaultdict(Counter), Counter()
    for lookup in snapshot.dns_lookups.values():
        resolver_counts[lookup.resolver][lookup.status] += 1
        if not lookup.complete:
            domain = "reverse" if is_address(lookup.query_name) else ".".join(lookup.query_name.rstrip(".").split(".")[-2:])
            failure_domains[(lookup.resolver, domain)] += 1
            logger.debug("TOPOLOGY2 DNS question incomplete resolver=%s name=%s type=%s status=%s error=%s",
                lookup.resolver, lookup.query_name, lookup.record_type, lookup.status, lookup.error)
    for server, counts in sorted(resolver_counts.items()):
        logger.info("TOPOLOGY2 DNS resolver summary resolver=%s questions=%s statuses=%s",
            server, sum(counts.values()), dict(counts))
    for (server, domain), count in sorted(failure_domains.items()):
        logger.info("TOPOLOGY2 DNS incomplete domain resolver=%s domain=%s questions=%s", server, domain, count)
    logger.info("TOPOLOGY2 DNS ready candidates=%s questions=%s bindings=%s failures=%s limits=%s",
                len(references), len(snapshot.dns_lookups), sum(len(host.dns_names) for host in snapshot.hosts.values()), failures, len(issues))
