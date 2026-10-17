"""Apply one declared equipment classification to the reconciled graph views."""
from __future__ import annotations

from dataclasses import replace
import re

from .normalization import classify_record
from .class_factory import factory_for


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
        snmp_type = next((value.snmp_type for value in (interface, port)
                          if value is not None and value.snmp_type is not None), None)
        classified = classify_record({"physical_evidence": bool(port and port.pci_address),
                                      "interface_type": snmp_type}, key,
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
            from .records import from_mapping, to_mapping
            values = {name: value for name, value in to_mapping(port, declaration).items() if name in fields}
            interface = from_mapping(factory_for(declaration).classes["Interface"], {**values, "addresses": {}})
        if interface is not None:
            neighbors = tuple(interface.lldp_neighbors)
            if port:
                neighbors += tuple(item for item in port.lldp_neighbors if item not in neighbors)
            interfaces[key] = replace(interface, kind=kind, lldp_neighbors=neighbors)
        if port is None and interface is not None and kind == "physical":
            from .records import from_mapping, to_mapping
            values = {name: value for name, value in to_mapping(interface, declaration).items()
                      if name in declaration.kinds["Port"]["fields"]}
            ports[key] = from_mapping(factory_for(declaration).classes["Port"], {**values, "kind": kind})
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
    units = declaration.normalization.get("interface_units", {})
    if host.platform in units.get("platforms", []):
        for key, interface in list(interfaces.items()):
            if interface.kind != "subinterface" or interface.snmp_type not in units["snmp_types"]:
                continue
            matched = re.fullmatch(units["name_pattern"], interface.name or "")
            parents = [item for item in interfaces.values() if matched and item.name == matched["parent"]]
            if len(parents) == 1 and not interface.parent:
                interfaces[key] = replace(interface, parent=parents[0].name)
                if origins is not None:
                    base = origins.get((host.name, "network"), {})
                    evidence = base.get(f"interfaces.{key}.snmp_type", {})
                    base[f"interfaces.{key}.parent"] = {**evidence, "source": "classification", "state": "ok"}
                    origins[(host.name, "network")] = base
    host.network.interfaces = interfaces
    host.hardware.ports = ports
    # Classify after reconciliation too: model/vendor/bus may come from a
    # different source than capacity or the initial block-device observation.
    from .records import to_mapping
    disks = {}
    for key, disk in host.hardware.disks.items():
        kind = classify_record(to_mapping(disk, declaration), key, policies["disk_device"], host.platform)
        if kind == "unknown" and disk.kind is not None:
            kind = disk.kind
        if origins is not None and kind != disk.kind:
            origins.setdefault((host.name, "hardware.disks"), {})[f"{key}.kind"] = {
                "source": "classification", "observed_at": None, "attempted_at": None,
                "state": "partial" if kind == "unknown" else "ok"}
        disks[key] = replace(disk, kind=kind)
    host.hardware.disks = disks



def _hardware_rule(branch, value, declaration):
    """Match schema-declared hardware descriptions without hostname heuristics.

    The declaration owns manufacturer/model/chassis vocabularies and rule order;
    this function only executes conjunctive case-insensitive matching. A vendor
    or serial alone is never made into evidence by the matching algorithm.
    """
    import re

    if not isinstance(value, dict):
        return None
    policy = declaration.host_classification["hardware_evidence"]
    fields = {name: str(value.get(name) or "").strip().casefold()
              for name in ("vendor", "model", "family")}
    fields["form_factor"] = str(value.get("type") or value.get("form_factor") or "").strip().casefold()
    fields["text"] = f"{fields['vendor']} {fields['model']}"
    for rule in policy["rules"]:
        # Board identity can corroborate a declared chassis/form factor only;
        # it must never match server-product or vendor-only rules by itself.
        if branch == "hardware.server.board" and (not rule.get("known_vendor")
                or "form_factor" not in rule["match"]):
            continue
        if rule.get("known_vendor") and not re.search(policy["physical_vendors"], fields["vendor"], re.IGNORECASE):
            continue
        matched = True
        for name, condition in rule["match"].items():
            if "pattern" in condition:
                matched = bool(re.search(condition["pattern"], fields[name], re.IGNORECASE))
            else:
                matched = fields[name] in {text.casefold() for text in condition["values"]}
            if not matched:
                break
        if matched:
            return rule
    return None


def _hardware_evidence(branch, value, declaration):
    """Expose placement and role from the matched declarative hardware rule."""
    rule = _hardware_rule(branch, value, declaration)
    if rule:
        return rule["placement"], rule.get("role")
    return None, None


def finalize_host_classification(snapshot, declaration):
    """Classify the fully merged graph and preserve conflicting source evidence.

    Host placement and functional role are independent. Guest observations from
    a lower-priority source must not be erased by a preferred 'host' observation:
    a guest can run a nested hypervisor. All supporting evidence remains visible
    in the inventory report; final indexes are rebuilt by the caller afterwards.
    """
    from .records import to_mapping

    evidence_policy = declaration.host_classification["hardware_evidence"]
    guest_roles = {role.casefold() for role in evidence_policy["guest_roles"]}
    host_roles = {role.casefold() for role in evidence_policy["host_roles"]}
    reports = []
    by_host = {}
    complete_nonguest = set()
    for (name, source, branch), observation in snapshot.inventory_observations.items():
        if branch in {"hardware.server", "hardware.chassis", "virtualization"}:
            by_host.setdefault(name, []).append((branch, observation.value, source))
            if (branch == "virtualization" and getattr(observation, "complete", False)
                    and str(observation.value.get("role") or "").casefold() in host_roles
                    and not observation.value.get("guest_technologies")):
                complete_nonguest.add(name)
    conflicts = snapshot.inventory_report.setdefault("conflicts", [])
    for host in snapshot.hosts.values():
        evidence = []
        candidates = []
        for branch in ("hardware.server", "hardware.chassis", "virtualization"):
            value = host
            for part in branch.split("."):
                value = getattr(value, part, None)
            if value is not None:
                candidates.append((branch, to_mapping(value, declaration), "merged"))
        # SMBIOS vendor/product and chassis type commonly arrive in different
        # branches. Combine only their classification fields, retaining both
        # original branches above for conflicting virtual signatures.
        server = to_mapping(host.hardware.server, declaration) or {}
        chassis = to_mapping(host.hardware.chassis, declaration) or {}
        combined = {"vendor": server.get("vendor") or chassis.get("vendor"),
                    "model": server.get("model") or chassis.get("model"),
                    "family": server.get("family"),
                    "form_factor": server.get("form_factor") or chassis.get("type")}
        if any(combined.values()):
            candidates.append(("hardware", combined, "merged"))
        candidates.extend(by_host.get(host.name, ()))
        # Motherboard packaging is a fallback, not a competing system-product
        # role. Keep all direct-source candidates so real conflicts still show.
        direct_role = any(_hardware_evidence(branch, value, declaration)[1]
                          for branch, value, _ in candidates if branch != "virtualization")
        board = server.get("board") or {}
        if not direct_role and board.get("vendor") and combined["form_factor"]:
            candidates.append(("hardware.server.board", {
                "vendor": board["vendor"], "family": server.get("family"),
                "form_factor": combined["form_factor"]}, "merged"))
        header_origins = snapshot.inventory_origins.get((host.name, ""), {})
        retained_machine = header_origins.get("machine_type", {}).get("source") == "previous_classification"
        retained_role = header_origins.get("device_type", {}).get("source") == "previous_classification"
        if host.machine_type == "virtual" and (not retained_machine or host.name not in complete_nonguest):
            evidence.append({"path": "machine_type", "source": "previous_classification" if retained_machine else "registration", "value": "virtual", "placement": "virtual"})
        if host.hosted_on is not None:
            evidence.append({"path": "hosted_on", "source": "merged", "placement": "virtual"})
        if host.device_type == "vm" and not retained_role:
            evidence.append({"path": "device_type", "source": "registration", "value": "vm", "placement": "virtual"})
        for branch, value, source in candidates:
            rule = None
            if not isinstance(value, dict):
                continue
            if branch == "virtualization":
                role = str(value.get("role") or "").casefold()
                guests = value.get("guest_technologies") or ()
                placement = "virtual" if role in guest_roles or guests else None
                device = None
            else:
                rule = _hardware_rule(branch, value, declaration)
                placement, device = (rule["placement"], rule.get("role")) if rule else (None, None)
            if placement or device:
                evidence.append({"path": branch, "source": source, "value": value,
                                 "placement": placement, "role": device,
                                 "role_basis": "product" if device and ("model" in rule["match"] or "family" in rule["match"]) else "packaging"})
        placements = {item["placement"] for item in evidence if item.get("placement")}
        before = host.machine_type
        before_role = host.device_type
        if "virtual" in placements:
            host.machine_type = "virtual"
        elif "physical" in placements:
            host.machine_type = "physical"
        # No evidence is not physical evidence. Retain a known prior decision;
        # new incomplete hosts stay explicitly unknown.
        if placements == {"physical", "virtual"}:
            conflict = {"host": host.name, "branch": "", "path": "machine_type",
                        "reason": "guest and physical hardware evidence disagree; guest placement retained",
                        "preferred": "virtual", "other": "physical"}
            if conflict not in conflicts:
                conflicts.append(conflict)
        if host.machine_type == "physical" and retained_role and host.device_type == "vm":
            host.device_type = None
        product_roles = {item["role"] for item in evidence if item.get("role") and item.get("role_basis") == "product"}
        roles = product_roles or {item["role"] for item in evidence if item.get("role")}
        # A previous packaging-only role must not block newly acquired product
        # evidence. Current monitoring labels remain explicit operator input.
        if len(roles) == 1 and (host.device_type in (None, "unknown") or (product_roles and retained_role)):
            host.device_type = next(iter(roles))
        elif len(roles) > 1:
            conflict = {"host": host.name, "branch": "", "path": "device_type",
                        "reason": "hardware role evidence disagrees", "preferred": host.device_type,
                        "other": sorted(roles)}
            if conflict not in conflicts:
                conflicts.append(conflict)
        if evidence:
            reports.append({"host": host.name, "machine_type": host.machine_type,
                            "device_type": host.device_type, "evidence": evidence})
        if host.machine_type != before:
            snapshot.inventory_origins.setdefault((host.name, ""), {})["machine_type"] = {
                "source": "classification", "observed_at": None, "attempted_at": None,
                "state": "partial" if len(placements) > 1 else "ok"}
        if host.device_type != before_role:
            snapshot.inventory_origins.setdefault((host.name, ""), {})["device_type"] = {
                "source": "classification", "observed_at": None, "attempted_at": None,
                "state": "partial" if len(roles) > 1 else "ok"}
    snapshot.inventory_report["host_classification"] = reports
