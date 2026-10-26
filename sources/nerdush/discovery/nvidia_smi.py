"""Read NVIDIA's XML device report and join it to PCI inventory by full BDF.

The normal console table is intended for people. XML exposes independent GPU
records, explicit units and the driver-supported CUDA version without depending
on column spacing. No process list, BAR1 capacity or inferred model capacity is
used as framebuffer memory.
"""
from __future__ import annotations

import re
from decimal import Decimal
from xml.etree import ElementTree as ET

from .pci import PciGpuInventory, pci_address


def _text(value):
    value = value.strip() if isinstance(value, str) else ""
    return value if value and value.casefold() not in {"n/a", "na", "unknown", "not supported", "[not supported]"} else None


def _memory(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s+(B|KiB|MiB|GiB)", value or "")
    if not match:
        return None
    size = Decimal(match[1]) * {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}[match[2]]
    return int(size) if size > 0 and size == size.to_integral_value() else None


def nvidia_inventory(stdout: str) -> PciGpuInventory:
    """Return only explicitly reported static device data, retaining partials."""
    if not isinstance(stdout, str) or len(stdout) > 8 * 1024 * 1024 or "<!ENTITY" in stdout:
        return PciGpuInventory([], ("invalid NVIDIA XML report",))
    try:
        root = ET.fromstring(stdout)
    except ET.ParseError:
        return PciGpuInventory([], ("invalid NVIDIA XML report",))
    if root.tag != "nvidia_smi_log":
        return PciGpuInventory([], ("unexpected NVIDIA XML root",))
    driver = _text(root.findtext("driver_version")) or _text(root.findtext("kmd_version"))
    cuda = _text(root.findtext("cuda_version")) or _text(root.findtext("cuda_umd_version"))
    rows, issues, identities = [], [], {}
    for gpu in root.findall("gpu"):
        try:
            address = pci_address(gpu.findtext("pci/pci_bus_id") or gpu.get("id", ""))
        except ValueError:
            issues.append("NVIDIA device has an invalid PCI address")
            continue
        row = {"pci_address": address, "vendor": "NVIDIA Corporation", "vendor_id": "10de", "inventory_reported": True}
        for key, value in {"model": _text(gpu.findtext("product_name")),
                           "uuid": _text(gpu.findtext("uuid")), "serial": _text(gpu.findtext("serial")),
                           "driver_version": driver, "cuda_version": cuda,
                           "memory_bytes": _memory(gpu.findtext("fb_memory_usage/total"))}.items():
            if value is not None:
                row[key] = value
        if address in identities:
            if identities[address] != row:
                issues.append("conflicting NVIDIA records for " + address)
            continue
        identities[address] = row
        rows.append(row)
    count = _text(root.findtext("attached_gpus"))
    if count is not None and (not count.isdecimal() or int(count) != len(rows)):
        issues.append("NVIDIA device count does not match accepted records")
    return PciGpuInventory(rows, tuple(dict.fromkeys(issues)))


def merge_nvidia(pci_rows: list[dict], nvidia_rows: list[dict]) -> list[dict]:
    """Enrich the same host's exact PCI device; never join by index or model."""
    result = {row["pci_address"]: dict(row) for row in pci_rows}
    for row in nvidia_rows:
        address = row["pci_address"]
        previous = result.get(address, {})
        # Preserve the lspci observation (raw_record) and the decoded NVIDIA
        # observation separately inside source evidence. Only selected fields
        # are projected into the canonical GPU by YAML.
        result[address] = {**previous, **row, "nvidia_smi_record": dict(row)}
    return list(result.values())
