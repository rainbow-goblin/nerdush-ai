"""Run one collection pass and publish a new snapshot.

Order is by cost, not by convenience: the host list and the Check_MK inventory
answer in seconds, so a pass that is cut short still leaves a usable graph.
Nothing here contacts a host; the first pass reuses what the running process
already holds.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from .collectors import asset_of, host_lldp, host_ports, ipairs
from .merge import MergeRejected, merge
from .model import Fragment, Snapshot
from .schema import Declaration
from .sources import RawData, read_inventory, read_livestatus, read_resident

logger = logging.getLogger(__name__)

_PLATFORM_BY_PRODUCT = (
    ("pfSense", "pfsense", "firewall"),
    ("Juniper", "junos", "switch"),
    ("HPE Comware", "comware", "switch"),
    ("Supermicro Switch", "supermicro", "switch"),
    ("TrueNAS", "freebsd", "storage"),
    ("FreeBSD", "freebsd", None),
)


def _now() -> str:
    return f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"


# Produce the platform, device role and machine kind of one host.
def classify(inventory: Any, facts: dict[str, Any] | None, labels: Any) -> tuple[str, str | None, str]:
    system = ipairs(inventory, "hardware/system")
    product = str(system.get("product") or "")
    for marker, platform, device in _PLATFORM_BY_PRODUCT:
        if product.startswith(marker) or marker in product:
            break
    else:
        platform, device = "", None
        if isinstance(labels, dict) and labels.get("cmk/os_family"):
            platform = str(labels["cmk/os_family"])
        elif (facts or {}).get("ansible_system") == "Linux":
            platform = "linux"
    if isinstance(labels, dict) and labels.get("cmk/device_type") and device is None:
        device = str(labels["cmk/device_type"])
    machine = "physical"
    if (facts or {}).get("ansible_virtualization_role") == "guest":
        machine = "virtual"
    elif system.get("manufacturer") in {"QEMU", "VMware, Inc.", "Xen", "innotek GmbH"}:
        machine = "virtual"
    return platform, device, machine


async def collect(client: Any, repository: Any) -> RawData:
    raw = RawData()
    try:
        raw.hosts, raw.services = await read_livestatus(client)
    except Exception as exc:  # the pass continues on whatever else is available
        raw.failures["livestatus"] = str(exc)
        logger.exception("TOPOLOGY2 livestatus read failed")
    try:
        raw.inventory = await read_inventory(client)
    except Exception as exc:
        raw.failures["checkmk_inventory"] = str(exc)
        logger.exception("TOPOLOGY2 inventory read failed")
    try:
        raw.facts, raw.nmap = read_resident(repository)
    except Exception as exc:
        raw.failures["resident"] = str(exc)
        logger.exception("TOPOLOGY2 resident read failed")
    return raw


def build(raw: RawData, declaration: Declaration) -> Snapshot:
    """Merge every fragment of one pass into a fresh snapshot."""

    snapshot = Snapshot()
    observed_at = _now()
    for name in sorted(raw.hosts):
        row = raw.hosts[name]
        inventory = raw.inventory.get(name)
        facts = raw.facts.get(name)
        ports_fragment = host_ports(inventory, facts, observed_at)
        anchor = asset_of(inventory, facts, ports_fragment.value or {})
        if anchor is None:
            logger.info("TOPOLOGY2 host without identity evidence name=%s", name)
            continue
        anchor_kind, asset = anchor
        platform, device, machine = classify(inventory, facts, row.get("labels"))
        if not platform:
            logger.info("TOPOLOGY2 host without a platform name=%s", name)
            continue
        header: dict[str, Any] = {
            "name": name,
            "identity_anchor": anchor_kind,
            "platform": platform,
            "machine_type": machine,
            "criticality": str((row.get("labels") or {}).get("cmk/criticality") or "production"),
        }
        if device:
            header["device_type"] = device
        if row.get("address"):
            header["checkmk_address"] = str(row["address"])
        groups = row.get("groups") or []
        if groups:
            header["checkmk_group"] = str(groups[0])
        merge(snapshot, Fragment(
            asset=asset, path="", state="ok", function="host_registration",
            observed_at=observed_at, value=header), declaration)
        _merge_branch(snapshot, declaration, ports_fragment, asset, ("Hardware", "ports"))
        ports = (snapshot.hosts[asset].get("hardware") or {}).get("ports") or {}
        if ports and inventory is not None:
            lldp = host_lldp(inventory, ports, observed_at)
            for port_name, neighbour in (lldp.value or {}).items():
                ports[port_name]["lldp_neighbor"] = neighbour
    return snapshot


def _merge_branch(
    snapshot: Snapshot, declaration: Declaration, fragment: Fragment,
    asset: str, declared_as: tuple[str, str],
) -> None:
    located = Fragment(
        asset=asset, path=fragment.path, state=fragment.state, function=fragment.function,
        observed_at=fragment.observed_at, value=fragment.value,
        incomplete=fragment.incomplete, reason=fragment.reason, rejected=fragment.rejected,
    )
    try:
        merge(snapshot, located, declaration, declared_as=declared_as)
    except MergeRejected as exc:
        logger.warning("TOPOLOGY2 fragment rejected asset=%s path=%s reason=%s",
                       asset, fragment.path, exc)
