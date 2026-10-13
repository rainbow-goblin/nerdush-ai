"""Decode pciutils' tagged records without guessing GPU identity from vendors.

The fixed collector requests ``lspci -D -nn -vmm``. Numeric display class IDs
select controllers; NVIDIA audio, USB and bridge functions are not GPUs. Names
are source observations, not a lookup database or inferred product properties.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_ADDRESS = re.compile(
    r"(?:(?P<domain>[0-9a-fA-F]{4}|[0-9a-fA-F]{8}):)?"
    r"(?P<bus>[0-9a-fA-F]{2}):(?P<device>[0-9a-fA-F]{2})\.(?P<function>[0-7])"
)
_NAMED_ID = re.compile(r"^(.*?)\s*\[([0-9a-fA-F]{4})\]$")


def pci_address(value: str) -> str:
    """Canonicalize the full PCI domain/bus/device/function identity."""
    match = _ADDRESS.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None or int(match["device"], 16) > 31:
        raise ValueError("invalid PCI address")
    return (f"{int(match['domain'] or '0', 16):08x}:"
            f"{match['bus'].lower()}:{match['device'].lower()}.{match['function']}")


def _named_id(value: str) -> tuple[str | None, str | None]:
    """Separate the terminal numeric ID, retaining brackets inside model names."""
    match = _NAMED_ID.fullmatch(value)
    if match:
        name = match[1].strip()
        if name.casefold() in {"device", "unknown device"}:
            name = ""
        return name or None, match[2].lower()
    if re.fullmatch(r"[0-9a-fA-F]{4}", value):
        return None, value.lower()
    return None, None


@dataclass(frozen=True, slots=True)
class PciGpuInventory:
    """Complete accepted rows plus diagnostics for incomplete PCI observations."""

    rows: list[dict]
    issues: tuple[str, ...] = ()


def gpu_inventory(stdout: str) -> PciGpuInventory:
    """Read unordered tagged records, excluding every non-display function.

    Empty successful output is a complete empty inventory. Malformed records
    and conflicting identities make the branch partial, preserving previous
    evidence during reconciliation instead of asserting hardware absence.
    """
    rows, issues, devices = [], [], {}
    for block in re.split(r"\n\s*\n", stdout.strip()) if stdout.strip() else ():
        tags, repeated, malformed = {}, set(), False
        for line in block.splitlines():
            tag, separator, value = line.partition(":")
            if not separator or not tag:
                malformed = True
                continue
            if tag in tags:
                repeated.add(tag)
            tags[tag] = value.strip()
        class_name, class_id = _named_id(tags.get("Class", ""))
        if class_id is None or malformed or repeated & {"Slot", "Class", "Vendor", "Device"}:
            issues.append("malformed PCI controller record")
            continue
        if not class_id.startswith("03"):
            continue
        try:
            address = pci_address(tags.get("Slot", ""))
        except ValueError:
            issues.append("display controller has an invalid PCI address")
            continue
        row = {"pci_address": address, "class_id": class_id,
               "inventory_reported": True, "raw_record": block}
        if class_name:
            row["class_name"] = class_name
        for tag, name_field, id_field in (
            ("Vendor", "vendor", "vendor_id"), ("Device", "model", "device_id"),
            ("SVendor", "subsystem_vendor", "subsystem_vendor_id"),
            ("SDevice", "subsystem_model", "subsystem_device_id"),
        ):
            if tag not in tags:
                if tag in {"Vendor", "Device"}:
                    issues.append(f"display controller {address} lacks {tag}")
                continue
            name, numeric_id = _named_id(tags[tag])
            if numeric_id is None:
                issues.append(f"display controller {address} has an invalid {tag} ID")
                continue
            row[id_field] = numeric_id
            if name:
                row[name_field] = name
        if "Rev" in tags:
            if re.fullmatch(r"[0-9a-fA-F]{2}", tags["Rev"]):
                row["revision"] = tags["Rev"].lower()
            else:
                issues.append(f"display controller {address} has an invalid revision")
        identity = {key: value for key, value in row.items() if key != "raw_record"}
        if address in devices:
            if devices[address] != identity:
                issues.append(f"conflicting PCI display records for {address}")
            continue
        devices[address] = identity
        rows.append(row)
    return PciGpuInventory(rows, tuple(dict.fromkeys(issues)))
