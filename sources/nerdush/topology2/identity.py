"""Allocate graph-local asset keys and resolve observed LLDP identity evidence.

UUID and serial priority belongs to host registration. This module only chooses
which physical MAC may be used when those anchors are unavailable. Selection is
independent of source row order, link state and the numerical value of a MAC.
"""

from __future__ import annotations

import re
import hashlib
import secrets
from dataclasses import dataclass
from typing import Any

from .normalization import normalize, normalize_mac
from .schema import Declaration


def unique_asset(candidate: str, occupied) -> str:
    """Reserve no external state: salt a colliding key until this graph is unique.

    Two source hosts can report the same UUID, serial or MAC. Keep both records
    rather than interpreting equal hardware evidence as proof they are one host.
    Random material exists only during allocation; no salt/checkpoint is saved.
    """
    asset = candidate
    while asset in occupied:
        material = candidate + ":salt=" + secrets.token_hex(32)
        asset = "asset:sha256:" + hashlib.sha256(material.encode()).hexdigest()
    return asset


def check_assets(snapshot) -> None:
    """Verify every graph key matches its host and no host ID is duplicated."""
    seen = set()
    for key, host in snapshot.hosts.items():
        if key != host.asset or host.asset in seen:
            raise ValueError("topology2 asset keys must be unique and match their hosts")
        seen.add(host.asset)


def hardware_asset_references(host, declaration):
    """Resolve earlier hardware-derived keys after stronger evidence becomes available.

    These are derived lookup postings, never a name-based identity merge or a
    persisted asset store. Shared evidence deliberately yields ambiguous refs.
    """
    from uuid import UUID
    from .collectors import _digest, usable
    from .records import to_mapping

    hardware = getattr(host, "hardware", None)
    if hardware is None:
        return set()
    server = to_mapping(getattr(hardware, "server", None)) or {}
    chassis = to_mapping(getattr(hardware, "chassis", None)) or {}
    references = set()
    if usable(server.get("product_uuid")):
        try:
            value = UUID(server["product_uuid"])
            if value.int not in {0, (1 << 128) - 1}:
                references.add(_digest(f"uuid={value}"))
        except ValueError:
            pass
    for serial in (server.get("serial"), chassis.get("serial")):
        if usable(serial):
            references.add(_digest(f"serial={serial.strip()}"))
    selected = select_identity_port(to_mapping(getattr(hardware, "ports", None)) or {},
        platform=getattr(host, "platform", ""), declaration=declaration)
    if selected:
        references.add(_digest(f"base_mac={selected.mac}"))
    return references


@dataclass(frozen=True, slots=True)
class IdentityPort:
    """The selected physical observation, kept so registration can explain its ID."""

    name: str
    mac: str
    index: int | None


def _natural_name(name: str) -> tuple:
    """Order numbered names numerically, so nic2 precedes nic10."""

    return tuple((0, int(part)) if part.isdigit() else (1, part.casefold())
                 for part in re.split(r"(\d+)", name))


def select_identity_port(
    ports: dict[str, Any], *, platform: str = "", declaration: Declaration | None = None,
) -> IdentityPort | None:
    """Choose the first usable physical card, preferring Junos management NICs.

    Recheck schema classification instead of trusting a caller's physical label:
    VLANs, bridges, aggregates and internal interfaces cannot identify a host.
    Missing/malformed indexes sort after positive indexes. Names break ties and
    provide a deterministic fallback; MAC values never decide which card wins.
    A link being down does not change its eligibility.
    """

    if declaration is None:
        from .merge import default_declaration
        declaration = default_declaration()
    policy = declaration.identity.get("mac_anchor", {})
    preferred = policy.get("preferred_interfaces", {}).get(platform, [])
    order = policy.get("order", ["snmp_index", "natural_name"])
    candidates: list[IdentityPort] = []
    for name, port in ports.items():
        if not isinstance(name, str) or not isinstance(port, dict):
            continue
        if port.get("kind") not in {None, "physical"}:
            continue
        classification = normalize({"name": name}, "Interface", declaration,
                                   source="checkmk.interface", platform=platform)
        if classification.key != name or classification.value.get("kind") != "physical":
            continue
        mac = normalize_mac(port.get("mac"))
        if mac is None:
            continue
        index = port.get("snmp_index")
        candidates.append(IdentityPort(name, mac, index if type(index) is int and index > 0 else None))

    def rank(port: IdentityPort) -> tuple:
        """Apply platform preference before the declared physical-card ordering."""

        preference = next((i for i, pattern in enumerate(preferred)
                           if re.fullmatch(pattern, port.name)), len(preferred))
        fields = {
            "snmp_index": (port.index is None, port.index or 0),
            "natural_name": _natural_name(port.name),
        }
        return (preference, *(fields[field] for field in order), port.name)

    return min(candidates, key=rank) if candidates else None


def lldp_assets(observation, references, snapshot):
    """Intersect known LLDP locators in the existing generation identity index.

    Unknown advertised names (including NIC product names) supply no identity.
    A port MAC is also a host locator, but only a complete unicast MAC qualifies;
    interface names and bare numbers never enter the host-name namespace.
    Known conflicting locators deliberately produce no candidate.
    """
    from .query_common import member
    from .dns_enrichment import reference_is_current

    evidence = []
    for field, namespace in (("system", "by_name"), ("management_address", "by_ip"),
                             ("chassis_id", "by_mac"), ("port", "by_mac")):
        value = member(observation, field)
        if namespace == "by_mac":
            value = normalize_mac(value)
        if not value:
            continue
        key = str(value).strip().casefold().rstrip(".")
        registry = references.get(namespace, {})
        matches = set(registry.get(key, ()))
        # The canonical reverse index includes every case variant. An exact
        # namespace hit must not hide another host posted as e.g. SWITCH/ switch.
        canonical = snapshot.by_reference.get(key, set())
        if snapshot.indexes is None or not canonical.issubset(matches):
            for reference, assets in registry.items():
                if str(reference).casefold().rstrip(".") == key:
                    matches.update(assets)
        if matches:
            # Expired DNS/discovery-only locators cannot override retained IDs.
            matches = {asset for asset in matches if asset in snapshot.hosts and
                reference_is_current(snapshot.hosts[asset], key,
                    snapshot.connection_targets.get(asset, {}).get("address"))}
            if matches:
                evidence.append(matches)
    return set.intersection(*evidence) if evidence else set()
