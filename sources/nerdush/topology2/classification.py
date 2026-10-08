"""Apply one declared equipment classification to the reconciled graph views."""
from __future__ import annotations

from dataclasses import replace

from .normalization import classify_record


def reconcile_host(snapshot, asset, declaration, previous=None, origins=None):
    """Retain known types on weak evidence and share the final interface decision.

    Logical observations remain in the network view and in source side tables.
    Hardware ports contain physical devices only. No vanished interface is
    recreated merely because it appeared in the previous collection.
    """
    host = snapshot.hosts[asset]
    policies = declaration.normalization["classifications"]
    interfaces = dict(host.network.interfaces)
    ports = dict(host.hardware.ports)
    fields = declaration.kinds["Interface"]["fields"]
    for key in sorted(set(interfaces) | set(ports)):
        interface, port = interfaces.get(key), ports.get(key)
        # Conflicting MAC observations are different devices, not shared views.
        if interface and port and interface.mac and port.mac and interface.mac != port.mac:
            continue
        current = interface or port
        old = previous.network.interfaces.get(key) if previous else None
        old = old or (previous.hardware.ports.get(key) if previous else None)
        if old and old.mac and current.mac and old.mac != current.mac:
            old = None
        classified = classify_record({"physical_evidence": bool(port and port.pci_address)}, key,
                         policies["network_interface"], host.platform)
        kind = classified
        if kind == "unknown":
            kind = next((value for value in (current.kind, port.kind if port else None,
                         old.kind if old else None) if value and value != "unknown"), "unknown")
        if origins is not None and kind != current.kind:
            # Retained classification is not a fresh source measurement.
            origins.setdefault((host.name, "network"), {})[f"interfaces.{key}.kind"] = {
                "source": "classification", "observed_at": None, "attempted_at": None,
                "state": "partial" if classified == "unknown" else "ok"}
        if interface is None and kind != "physical":
            from .records import Interface, from_mapping, to_mapping
            values = {name: value for name, value in to_mapping(port, declaration).items() if name in fields}
            interface = from_mapping(Interface, {**values, "addresses": {}})
        if interface is not None:
            neighbors = tuple(interface.lldp_neighbors)
            if port:
                neighbors += tuple(item for item in port.lldp_neighbors if item not in neighbors)
            interfaces[key] = replace(interface, kind=kind, lldp_neighbors=neighbors)
        if port is None and interface is not None and kind == "physical":
            from .records import Port, from_mapping, to_mapping
            values = {name: value for name, value in to_mapping(interface, declaration).items()
                      if name in declaration.kinds["Port"]["fields"]}
            ports[key] = from_mapping(Port, {**values, "kind": kind})
            if origins is not None:
                interface_origins = origins.get((host.name, "network"), {})
                port_origins = origins.setdefault((host.name, "hardware.ports"), {})
                prefix = f"interfaces.{key}."
                for path, origin in interface_origins.items():
                    field = path.removeprefix(prefix)
                    if path.startswith(prefix) and field in values:
                        port_origins[f"{key}.{field}"] = origin.copy()
        if port:
            if kind == "physical" or kind == "unknown":
                ports[key] = replace(port, kind=kind)
            else:
                del ports[key]
        if origins is not None:
            # Both projections refer to the same classification evidence.
            source = origins.get((host.name, "network"), {}).get(f"interfaces.{key}.kind")
            if source and key in ports:
                origins.setdefault((host.name, "hardware.ports"), {})[f"{key}.kind"] = source.copy()
    host.network.interfaces = interfaces
    host.hardware.ports = ports
    host.hardware.disks = {key: replace(disk, kind=classify_record({"type": disk.type}, key, policies["disk_device"], host.platform))
                           for key, disk in host.hardware.disks.items()}
