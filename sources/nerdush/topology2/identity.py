"""Select the observed physical interface used by topology2's MAC fallback.

UUID and serial priority belongs to host registration. This module only chooses
which physical MAC may be used when those anchors are unavailable. Selection is
independent of source row order, link state and the numerical value of a MAC.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .normalization import normalize, normalize_mac
from .schema import Declaration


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
