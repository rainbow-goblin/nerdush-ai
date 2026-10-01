"""Project allow-listed Check_MK inventory fields into graph branches.

These collectors consume an already fetched tree. They do not contact hosts,
read Redis, parse monitoring prose, or borrow the first-generation graph.
Missing evidence stays missing; one bad row does not erase valid siblings.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

from .collectors import clean, ipairs, irows, usable


@dataclass(frozen=True, slots=True)
class Collection:
    """One projected branch and the gaps encountered while projecting it."""

    value: Any = None
    rejected: int = 0
    reason: str = ""

    @property
    def state(self) -> str:
        if self.value is None:
            return "failed"
        return "partial" if self.reason or self.rejected else "ok"


def _strings(row: dict[str, Any], names: dict[str, str]) -> dict[str, str]:
    """Copy nonempty usable strings under their declared destination names."""

    return {target: clean(row[source]) for source, target in names.items()
            if usable(row.get(source))}


def _integer(value: Any) -> bool:
    """Accept nonnegative inventory integers, excluding booleans."""

    return type(value) is int and value >= 0


def server(tree: Any, subtree: str) -> Collection:
    """Collect system identity and BIOS without inventing a hardware model."""

    row = ipairs(tree, subtree)
    value = _strings(row, {"manufacturer": "vendor", "version": "version",
                           "uuid": "product_uuid", "serial": "serial"})
    product = clean(row.get("product"))
    # Some agents incorrectly put uname output into hardware/system.product.
    # Keep the other evidence, but do not advertise that text as a server model.
    contaminated = product.startswith(("Linux ", "FreeBSD ", "Windows "))
    if usable(product) and not contaminated:
        value["model"] = product
    bios = ipairs(tree, "software/bios")
    if usable(bios.get("version")):
        detail = _strings(bios, {"version": "version", "vendor": "vendor"})
        date = bios.get("date")
        if type(date) is int:
            try:
                detail["date"] = datetime.fromtimestamp(date, UTC).date().isoformat()
            except (ValueError, OverflowError, OSError):
                pass
        elif usable(date):
            detail["date"] = clean(date)
        value["bios"] = detail
    return Collection(value or None, reason="hardware product contains OS text" if contaminated
                      else ("" if value else "no system inventory"))


def chassis(tree: Any, subtree: str) -> Collection:
    """Collect a switch chassis only when its declared identity is present."""

    row = ipairs(tree, subtree)
    value = _strings(row, {"manufacturer": "vendor", "model": "model", "serial": "serial"})
    if set(value) >= {"vendor", "model", "serial"}:
        return Collection(value)
    return Collection(reason="chassis vendor, model or serial is absent")


def os(tree: Any, subtree: str) -> Collection:
    """Preserve the OS name, version, codename and kernel reported by inventory."""

    row = ipairs(tree, subtree)
    value = _strings(row, {"name": "product", "version": "version",
                           "code_name": "codename", "kernel_version": "kernel"})
    if set(value) >= {"product", "version"}:
        return Collection(value)
    return Collection(reason="OS name or version is absent")


def cpu(tree: Any, subtree: str) -> Collection:
    """Translate explicit CPU counts; derive threads/core only from exact counts."""

    row = ipairs(tree, subtree)
    if not usable(row.get("model")):
        return Collection(reason="CPU model is absent")
    value: dict[str, Any] = {"model": clean(row["model"])}
    for source, target in (("cpus", "sockets"), ("cores_per_cpu", "cores_per_socket")):
        if _integer(row.get(source)) and row[source] > 0:
            value[target] = row[source]
    cores, threads = row.get("cores_per_cpu"), row.get("threads_per_cpu")
    if _integer(cores) and cores and _integer(threads) and threads and threads % cores == 0:
        value["threads_per_core"] = threads // cores
    return Collection(value)


def memory(tree: Any, subtree: str) -> Collection:
    """Collect usable RAM and populated DIMMs; sum installed RAM only without gaps."""

    pairs = ipairs(tree, subtree)
    value: dict[str, Any] = {}
    if _integer(pairs.get("total_ram_usable")):
        value["usable_bytes"] = pairs["total_ram_usable"]
    corrections = {clean(row.get("error_correction")) for row in irows(tree, subtree + "/arrays")}
    corrections.discard("")
    if len(corrections) == 1:
        value["error_correction"] = corrections.pop()
    rows = irows(tree, subtree + "/arrays/devices")
    modules: dict[str, Any] = {}
    rejected = 0
    for row in rows:
        size = row.get("size")
        if size == 0:  # an explicitly empty slot is not a missing DIMM
            continue
        slot = clean(row.get("locator"))
        if not slot or slot in modules or not _integer(size) or not size:
            rejected += 1
            continue
        module: dict[str, Any] = {"size_bytes": size}
        module.update(_strings(row, {"type": "type", "form_factor": "form_factor",
                                    "manufacturer": "manufacturer", "part_number": "part_number",
                                    "serial": "serial", "bank_locator": "bank"}))
        if set(module) >= {"size_bytes", "type", "form_factor"}:
            modules[slot] = module
        else:
            rejected += 1
    if modules:
        value["modules"] = modules
        if not rejected:
            value["installed_bytes"] = sum(item["size_bytes"] for item in modules.values())
    return Collection(value or None, rejected,
                      f"{rejected} invalid DIMM rows" if rejected else
                      ("" if value else "no memory inventory"))


def disks(tree: Any, subtree: str) -> Collection:
    """Use device names from fsnode, preserving explicit size/model/serial values."""

    value: dict[str, Any] = {}
    rejected = 0
    rows = irows(tree, subtree)
    for row in rows:
        fsnode = clean(row.get("fsnode"))
        name = PurePosixPath(fsnode).name if fsnode else ""
        if not name or name in value:
            rejected += 1
            continue
        disk: dict[str, Any] = _strings(row, {"product": "model", "serial": "serial"})
        if _integer(row.get("size")):
            disk["size_bytes"] = row["size"]
        # The sysfs namespace identifies the NVMe bus; a product-name guess
        # would not establish HDD/SSD technology for the remaining devices.
        if "/nvme/" in fsnode:
            disk.update(type="nvme", bus="nvme")
        if disk:
            value[name] = disk
        else:
            rejected += 1
    return Collection(value if rows else None, rejected,
                      f"{rejected} invalid disk rows" if rejected else
                      ("" if rows else "disk inventory is absent"))


def network(tree: Any, subtree: str) -> Collection:
    """Collect interface addresses and routes from explicit IPv4 inventory rows."""

    interfaces: dict[str, dict[str, Any]] = {}
    routes: list[dict[str, Any]] = []
    rejected = 0
    unsupported_ipv6 = 0
    interface_rows = irows(tree, subtree + "/interfaces")
    address_rows = irows(tree, subtree + "/addresses")
    route_rows = irows(tree, subtree + "/routes")
    for row in interface_rows:
        name = clean(row.get("name"))
        if name:
            interfaces.setdefault(name, {"addresses": {}})
    for row in address_rows:
        if row.get("type") != "ipv4":
            if row.get("type") == "ipv6":
                unsupported_ipv6 += 1
            continue  # IPv6 is outside the present declared schema.
        name, address, prefix = clean(row.get("device")), row.get("address"), row.get("prefixlength")
        try:
            ip = ipaddress.IPv4Address(address)
            if not name or not _integer(prefix) or prefix > 32 or ip.is_unspecified:
                raise ValueError("invalid address or interface")
        except (ValueError, TypeError):
            rejected += 1
            continue
        interfaces.setdefault(name, {"addresses": {}})["addresses"][str(ip)] = {
            "prefix": prefix, "dns_names": [],
        }
    for row in route_rows:
        target, interface = row.get("target"), clean(row.get("device"))
        try:
            if ipaddress.ip_network(target, strict=False).version == 6:
                unsupported_ipv6 += 1
                continue
            destination = str(ipaddress.IPv4Network(target, strict=False))
            if not interface:
                raise ValueError("route has no interface")
            route = {"destination": destination, "interface": interface,
                     "type": "default" if destination == "0.0.0.0/0" else
                     ("connected" if row.get("type") == "local" else "static")}
            if row.get("gateway"):
                route["gateway"] = str(ipaddress.IPv4Address(row["gateway"]))
        except (ValueError, TypeError):
            rejected += 1
            continue
        routes.append(route)
    value: dict[str, Any] = {}
    if interfaces:
        value["interfaces"] = interfaces
    if routes:
        value["routes"] = routes
    gaps = []
    if rejected:
        gaps.append(f"{rejected} invalid network rows")
    if unsupported_ipv6:
        gaps.append(f"{unsupported_ipv6} IPv6 rows outside the current schema")
    if not value:
        gaps.append("address and route inventory is absent")
    return Collection(value or None, rejected, "; ".join(gaps))


# This registry is the executable side of queries.yml's extract names. The
# catalogue chooses which branches run; unknown names fail visibly in build().
EXTRACTORS = {"server": server, "chassis": chassis, "os": os,
              "cpu": cpu, "memory": memory, "disks": disks, "network": network}
