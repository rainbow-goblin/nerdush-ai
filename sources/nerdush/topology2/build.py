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
from .livestatus import LivestatusReader
from .merge import MergeRejected, merge
from .model import Fragment, Snapshot
from .records import Port, to_mapping
from .sources import RawData, read_all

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


async def collect(reader: LivestatusReader, redis: Any, prefix: str) -> RawData:
    """Run one read-only pass over the sources this package owns."""

    return await read_all(reader, redis, prefix)


def build(raw: RawData) -> Snapshot:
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
        try:
            merge(snapshot, Fragment(
                asset=asset, path="", state="ok", function="host_registration",
                observed_at=observed_at, value=header))
        except MergeRejected as exc:
            logger.warning("TOPOLOGY2 header rejected name=%s reason=%s", name, exc)
            continue
        value = dict(ports_fragment.value or {})
        if value and inventory is not None:
            for port_name, neighbour in (host_lldp(inventory, value, observed_at).value or {}).items():
                value[port_name] = {**value[port_name], "lldp_neighbor": neighbour}
        _merge_branch(snapshot, Fragment(
            asset=asset, path="hardware.ports", state=ports_fragment.state,
            function=ports_fragment.function, observed_at=observed_at, value=value,
            reason=ports_fragment.reason, rejected=ports_fragment.rejected))
    return snapshot


def _merge_branch(snapshot: Snapshot, fragment: Fragment) -> None:
    try:
        merge(snapshot, fragment)
    except MergeRejected as exc:
        logger.warning("TOPOLOGY2 fragment rejected asset=%s path=%s reason=%s",
                       fragment.asset, fragment.path, exc)
