"""Parse Junos inventory and explicitly timestamped operational snapshots.

These parsers consume read-only RPC replies, not CLI prose or host-name rules.
Canonical projection and acquisition policy belong to YAML. Original safe RPC
trees remain available alongside the selected fields, including XML attributes.
"""
from __future__ import annotations

import ipaddress
import re
from collections import Counter
from decimal import Decimal, InvalidOperation

from .netconf_openssh import (
    _direct_children, _direct_text, _elements, _first_text, _integer, _root_name,
)


def selected(row):
    """Keep zero/false/empty collections while omitting unreported scalars."""
    return {key: value for key, value in row.items() if value is not None}


def number(value):
    """Read finite device measurements without accepting units as numbers."""
    try:
        result = float(value)
        return result if Decimal(str(result)).is_finite() else None
    except (ValueError, TypeError, InvalidOperation):
        return None


def attribute(item, name):
    """Read a namespaced Junos scalar attribute, retaining its actual value."""
    return next((value for key, value in item.attrib.items()
                 if key.rsplit("}", 1)[-1] == name), None)


def named(item, name):
    return next(_elements(item, name), None)


def contexts(reply):
    """Associate each XML node with its explicitly reported Routing Engine."""
    result = {}
    def walk(item, context=None):
        context = _direct_text(item, "re-name") or context
        result[item] = context
        for child in item:
            walk(child, context)
    walk(reply)
    return result


def measured(item, name, *, attr=None):
    node = named(item, name)
    if node is None:
        return None
    return number(attribute(node, attr) if attr else (node.text or "").strip())


def seconds(item, name):
    node = named(item, name)
    return _integer(attribute(node, "seconds")) if node is not None else None


def memory_bytes(text):
    """Junos RE capacities use binary KB/MB/GB; no unit means unknown."""
    match = re.search(r"(\d+(?:\.\d+)?)\s*([KMG]?B)\b", text or "", re.I)
    if not match:
        return None
    return int(Decimal(match[1]) * {"B": 1, "KB": 1024, "MB": 1024**2,
                                  "GB": 1024**3}[match[2].upper()])


def speed_mbps(text):
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?)b(?:it)?(?:ps|/s)\s*", text or "", re.I)
    if not match:
        return None
    value = Decimal(match[1]) * {"": Decimal("0.000001"), "k": Decimal("0.001"),
                               "m": 1, "g": 1000, "t": 1000000}[match[2].lower()]
    return int(value) if value > 0 and value == value.to_integral_value() else None


def network_value(text):
    """Expand Junos abbreviated IPv4 networks such as 192.0.2/24."""
    address, separator, prefix = (text or "").partition("/")
    if separator and ":" not in address and re.fullmatch(r"\d+(?:\.\d+){0,2}", address):
        address += ".0" * (3 - address.count("."))
    return ipaddress.ip_network(address + separator + prefix, strict=False)


def own_elements(item):
    """Walk one interface, never borrowing a logical child's L3 evidence."""
    yield item
    for child in item:
        if _root_name(child) != "logical-interface":
            yield from own_elements(child)


def addresses(item):
    result = []
    seen = set()
    for node in own_elements(item):
        if _root_name(node) == "interface-address":
            local = _direct_text(node, "ifa-local")
            destination = _direct_text(node, "ifa-destination")
            if not local:
                continue
            try:
                if "/" in local:
                    value = ipaddress.ip_interface(local)
                    address, prefix = str(value.ip), value.network.prefixlen
                else:
                    ip = ipaddress.ip_address(local)
                    network = network_value(destination) if destination else None
                    address = str(ip)
                    prefix = network.prefixlen if network and ip.version == network.version and ip in network else None
            except ValueError:
                continue
            if address not in seen:
                seen.add(address)
                result.append(selected({"address": address, "prefix_length": prefix}))
    # Terse replies and older Junos can omit the interface-address wrapper.
    for node in own_elements(item):
        if _root_name(node) != "ifa-local":
            continue
        raw = (node.text or "").strip()
        try:
            ip = ipaddress.ip_interface(raw) if "/" in raw else ipaddress.ip_address(raw)
            address = str(ip.ip) if "/" in raw else str(ip)
            if address not in seen:
                seen.add(address)
                result.append(selected({"address": address, "prefix_length": ip.network.prefixlen if "/" in raw else None}))
        except ValueError:
            continue
    return result


def interface_rows(reply):
    """Retain physical/logical records and repeated names in RE context."""
    result = []

    def row(item, parent, context):
        name = _direct_text(item, "name")
        if not name:
            return
        families = {(_direct_text(family, "address-family-name") or "unknown"): mtu
                    for family in _direct_children(item, "address-family")
                    if (mtu := _integer(_direct_text(family, "mtu"))) is not None and mtu > 0}
        mtu = _integer(_direct_text(item, "mtu"))
        if mtu is None and families and len(set(families.values())) == 1:
            mtu = next(iter(families.values()))
        bundle = next((_first_text(family, "ae-bundle-name")
                       for family in _direct_children(item, "address-family")
                       if _direct_text(family, "address-family-name") == "aenet"), None)
        counter_nodes = [child for child in item if _root_name(child) in
                         {"traffic-statistics", "input-error-list", "output-error-list"}]
        counters = {field.replace("-", "_"): value for node in counter_nodes for child in node
                    if (field := _root_name(child)) in {
                        "input-bytes", "output-bytes", "input-packets", "output-packets",
                        "input-errors", "output-errors", "input-drops", "output-drops",
                        "input-bps", "output-bps", "input-pps", "output-pps",
                    } and (value := _integer((child.text or "").strip())) is not None}
        data = selected({
            "name": name, "source_context": context,
            "parent": _direct_text(parent, "name") if parent is not None else None,
            "interface_type": 53 if parent is not None else None,
            "physical_evidence": parent is None and bool(re.fullmatch(r"(?:ge|xe|et|fe)-\d+/\d+/\d+(?::\d+)?", name)),
            "admin_status": _direct_text(item, "admin-status"),
            "oper_status": _direct_text(item, "oper-status"),
            "description": _direct_text(item, "description"),
            "macaddress": _direct_text(item, "current-physical-address") or _direct_text(item, "hardware-physical-address"),
            "mtu": mtu if mtu is not None and mtu > 0 else None,
            "mtu_by_family": families or None,
            "speed_mbps": speed_mbps(_direct_text(item, "speed")),
            "snmp_index": _integer(_direct_text(item, "snmp-index")),
            "link_type": _direct_text(item, "link-level-type"),
            "encapsulation": _direct_text(item, "encapsulation"),
            "master": bundle.split(".", 1)[0] if bundle else None,
            "addresses": addresses(item), "counters": counters or None,
            "last_flapped": _direct_text(item, "interface-flapped"),
        })
        data["unprefixed_addresses"] = [value["address"] for value in data["addresses"]
                                        if "prefix_length" not in value]
        result.append(data)

    def walk(node, context=None):
        context = _direct_text(node, "re-name") or context
        if _root_name(node) == "physical-interface":
            row(node, None, context)
            for logical in _direct_children(node, "logical-interface"):
                row(logical, node, context)
            return
        for child in node:
            walk(child, context)

    walk(reply)
    return result


def parse_lacp(reply):
    aggregates = []
    scope = contexts(reply)
    for item in _elements(reply, "lacp-interface-information"):
        name = _first_text(item, "aggregate-name")
        if not name:
            continue
        states, members, modes = [], set(), set()
        for state in _direct_children(item, "lag-lacp-state"):
            member = _direct_text(state, "name")
            if not member:
                continue
            members.add(member)
            role = _direct_text(state, "lacp-role")
            mode = (_direct_text(state, "lacp-activity") or "").lower()
            if role == "Actor" and mode in {"active", "passive"}:
                modes.add(mode)
            values = {"interface": member, "role": role, "activity": mode or None,
                      "timeout": _direct_text(state, "lacp-timeout")}
            for field in ("expired", "defaulted", "distributing", "collecting", "synchronization", "aggregation"):
                value = _direct_text(state, "lacp-" + field)
                if value in {"Yes", "No"}:
                    values[field] = value == "Yes"
            states.append(selected(values))
        for state in _direct_children(item, "lag-lacp-protocol"):
            member = _direct_text(state, "name")
            if member:
                members.add(member)
                states.append(selected({"interface": member, "role": "Protocol",
                    "receive_state": _direct_text(state, "lacp-receive-state"),
                    "transmit_state": _direct_text(state, "lacp-transmit-state"),
                    "mux_state": _direct_text(state, "lacp-mux-state")}))
        aggregates.append(selected({"name": name, "members": sorted(members),
                                   "source_context": scope[item],
                                   "lacp": next(iter(modes)) if len(modes) == 1 else None,
                                   "lacp_observations": states}))
    return {"netconf_aggregates": aggregates}


def parse_vlans(reply):
    """Normalize both pre-ELS EX and ELS QFX VLAN reply vocabularies."""
    rows = []
    scope = contexts(reply)
    for node in _elements(reply, "vlan", "l2ng-l2ald-vlan-instance-group"):
        els = _root_name(node) != "vlan"
        tag = _direct_text(node, "l2ng-l2rtb-vlan-tag" if els else "vlan-tag")
        name = _direct_text(node, "l2ng-l2rtb-vlan-name" if els else "vlan-name")
        if not tag or not tag.isdecimal() or not name:
            continue
        member_tag = "l2ng-l2rtb-vlan-member-interface" if els else "vlan-member-interface"
        members = [(entry.text or "").strip() for entry in _elements(node, member_tag)]
        instance = _direct_text(node, "l2ng-l2rtb-name") if els else _direct_text(node, "vlan-routing-instance")
        l3 = _first_text(node, "l2ng-l2rtb-vlan-l3-interface" if els else "vlan-l3-interface")
        rows.append(selected({"tag": tag, "name": name, "instance": instance, "source_context": scope[node],
            "members": sorted({member.rstrip("*") for member in members if member}),
            "active_members": sorted({member.rstrip("*") for member in members if member.endswith("*")}),
            "l3_interface": l3,
            "status": _direct_text(node, "vlan-status"), "owner": _direct_text(node, "vlan-owner")}))
    # VLAN IDs are local to an instance. Never union two conflicting instances.
    grouped = {}
    for row in rows:
        grouped.setdefault(row["tag"], []).append(row)
    result = []
    for tag, observations in grouped.items():
        common = {key: value for key, value in observations[0].items()
                  if key != "instance" and all(other.get(key) == value for other in observations)}
        result.append({"tag": tag, **common, "observations": observations})
    return {"netconf_vlans": result}


def parse_routing_engines(reply):
    rows = []
    scope = contexts(reply)
    for index, item in enumerate(_elements(reply, "route-engine")):
        slot = _direct_text(item, "slot")
        row = selected({"name": slot or str(index), "slot": _integer(slot),
            "source_context": scope[item],
            "model": _direct_text(item, "model"), "serial": _direct_text(item, "serial-number"),
            "role": _direct_text(item, "mastership-state"), "status": _direct_text(item, "status"),
            "usable_memory_bytes": memory_bytes(_direct_text(item, "memory-dram-size")),
            "installed_memory_bytes": memory_bytes(_direct_text(item, "memory-installed-size")),
            "temperature_celsius": measured(item, "temperature", attr="celsius"),
            "cpu_temperature_celsius": measured(item, "cpu-temperature", attr="celsius"),
            "uptime_seconds": seconds(item, "up-time"), "boot_time": _direct_text(item, "start-time"),
            "last_reboot_reason": _direct_text(item, "last-reboot-reason")})
        for source, target in {"cpu-user": "cpu_user_percent", "cpu-system": "cpu_system_percent",
                "cpu-idle": "cpu_idle_percent", "cpu-interrupt": "cpu_interrupt_percent",
                "memory-buffer-utilization": "memory_used_percent", "load-average-one": "load_one",
                "load-average-five": "load_five", "load-average-fifteen": "load_fifteen"}.items():
            value = measured(item, source)
            if value is not None:
                row[target] = value
        rows.append(row)
    result = {"netconf_routing_engines": rows}
    if len(rows) == 1:
        memory = selected({"usable_bytes": rows[0].get("usable_memory_bytes"),
                           "installed_bytes": rows[0].get("installed_memory_bytes")})
        if memory:
            result["netconf_memory"] = {**memory, "scope": "routing_engine"}
    return result


def parse_fpc(reply):
    rows = []
    for item in _elements(reply, "fpc"):
        slot, state = _direct_text(item, "slot"), _direct_text(item, "state")
        if slot is None or state == "Empty":
            continue
        rows.append(selected({"name": slot, "slot": _integer(slot), "status": state,
            "temperature_celsius": measured(item, "temperature"),
            "cpu_total_percent": measured(item, "cpu-total"),
            "cpu_interrupt_percent": measured(item, "cpu-interrupt"),
            "memory_bytes": memory_bytes((_direct_text(item, "memory-dram-size") or "") + " MB"),
            "memory_heap_percent": measured(item, "memory-heap-utilization"),
            "memory_buffer_percent": measured(item, "memory-buffer-utilization")}))
    return {"netconf_forwarding_engines": rows}


def parse_environment(reply):
    rows = []
    for item in _elements(reply, "environment-item"):
        name = _direct_text(item, "name")
        if name:
            rows.append(selected({"name": name, "category": _direct_text(item, "class"),
                "status": _direct_text(item, "status"),
                "temperature_celsius": measured(item, "temperature", attr="celsius"),
                "comment": _direct_text(item, "comment")}))
    return {"netconf_environment": rows}


def parse_alarms(reply):
    return {"netconf_alarms": [selected({"description": _direct_text(item, "alarm-description"),
        "severity": _direct_text(item, "alarm-class"), "category": _direct_text(item, "alarm-type"),
        "since": _direct_text(item, "alarm-time"), "since_epoch_seconds": seconds(item, "alarm-time")})
        for item in _elements(reply, "alarm-detail") if _direct_text(item, "alarm-description")]}


def parse_uptime(reply):
    boot = named(reply, "system-booted-time")
    return {"netconf_uptime": selected({
        "uptime_seconds": seconds(boot, "time-length") if boot is not None else None,
        "boot_time": _first_text(boot, "date-time") if boot is not None else None,
        "last_configured": _first_text(named(reply, "last-configured-time"), "date-time")
            if named(reply, "last-configured-time") is not None else None,
    })}


def parse_filesystems(reply):
    return {"netconf_filesystems": [selected({
        "device": _direct_text(item, "filesystem-name"), "mount": _direct_text(item, "mounted-on"),
        "total_blocks": _integer(_direct_text(item, "total-blocks")),
        "used_blocks": _integer(_direct_text(item, "used-blocks")),
        "available_blocks": _integer(_direct_text(item, "available-blocks")),
        "used_percent": measured(item, "used-percent"),
    }) for item in _elements(reply, "filesystem") if _direct_text(item, "filesystem-name")]}


def parse_neighbors(reply):
    rows = []
    for item in _elements(reply, "arp-table-entry", "ipv6-nd-entry"):
        ip = _direct_text(item, "ip-address") or _direct_text(item, "ipv6-nd-neighbor-address")
        try:
            ip = str(ipaddress.ip_address(ip))
        except ValueError:
            continue
        rows.append(selected({"address": ip,
            "mac": _direct_text(item, "mac-address") or _direct_text(item, "ipv6-nd-neighbor-l2-address"),
            "interface": _direct_text(item, "interface-name") or _direct_text(item, "ipv6-nd-interface-name"),
            "state": _direct_text(item, "ipv6-nd-state"),
            "flags": [_root_name(child) for node in _direct_children(item, "arp-table-entry-flags") for child in node]}))
    return {"netconf_neighbors": rows}


def parse_mac_table(reply):
    rows = []
    parents = {child: parent for parent in reply.iter() for child in parent}
    for item in _elements(reply, "mac-table-entry", "l2ng-mac-entry"):
        els = _root_name(item) == "l2ng-mac-entry"
        mac = _direct_text(item, "l2ng-l2-mac-address" if els else "mac-address")
        if not mac:
            continue
        interfaces = [(node.text or "").strip() for node in _elements(item,
            "l2ng-l2-mac-logical-interface" if els else "mac-interfaces") if (node.text or "").strip()]
        context = parents.get(item)
        instance = tag = None
        while context is not None:
            instance = instance or _direct_text(context, "l2ng-l2-mac-routing-instance")
            tag = tag or _direct_text(context, "l2ng-l2-vlan-id")
            context = parents.get(context)
        canonical = mac.lower() if re.fullmatch(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}", mac) and not int(mac[:2], 16) & 1 and mac != "00:00:00:00:00:00" else None
        rows.append(selected({"mac": canonical, "reported_mac": mac,
            "vlan": _direct_text(item, "l2ng-l2-mac-vlan-name" if els else "mac-vlan"),
            "vlan_tag": _integer(tag), "instance": instance,
            "interfaces": interfaces, "interface": interfaces[0] if len(interfaces) == 1 else None,
            "flags": _direct_text(item, "l2ng-l2-mac-flags" if els else "mac-type"),
            "age": _direct_text(item, "l2ng-l2-mac-age" if els else "mac-age")}))
    return {"netconf_mac_table": rows}


def parse_routes(reply):
    rows = []
    for table in _elements(reply, "route-table"):
        table_name = _direct_text(table, "table-name")
        for route in _direct_children(table, "rt"):
            destination = _direct_text(route, "rt-destination")
            try:
                destination = str(network_value(destination))
            except ValueError:
                continue
            for entry in _direct_children(route, "rt-entry"):
                protocol = _direct_text(entry, "protocol-name")
                hops = list(_direct_children(entry, "nh")) or [entry]
                for hop in hops:
                    gateway = _direct_text(hop, "to")
                    try:
                        gateway = str(ipaddress.ip_address(gateway)) if gateway else None
                    except ValueError:
                        gateway = None
                    rows.append(selected({"destination": destination, "interface": _direct_text(hop, "via"),
                        "gateway": gateway, "protocol": protocol, "table": table_name,
                        "type": {"Direct": "connected", "Local": "connected", "Static": "static"}.get(protocol, "unknown"),
                        "active": named(entry, "current-active") is not None,
                        "preference": _integer(_direct_text(entry, "preference")),
                        "age_seconds": seconds(entry, "age")}))
    return {"netconf_routes": rows}


def parse_virtual_chassis(reply):
    rows = []
    for item in _elements(reply, "member"):
        identifier = _direct_text(item, "member-id")
        if identifier is not None:
            rows.append(selected({"name": identifier,
                "model": _direct_text(item, "member-model"), "serial": _direct_text(item, "member-serial-number"),
                "role": _direct_text(item, "member-role"), "status": _direct_text(item, "member-status"),
                "priority": _integer(_direct_text(item, "member-priority"))}))
    return {"netconf_virtual_chassis": rows}


def parse_optics(reply):
    rows = []
    for port in _elements(reply, "physical-interface"):
        diagnostics = named(port, "optics-diagnostics")
        name = _direct_text(port, "name")
        if diagnostics is None or not name:
            continue
        values = selected({"temperature_celsius": measured(diagnostics, "module-temperature", attr="celsius"),
                           "voltage_volts": measured(diagnostics, "module-voltage")})
        lane_nodes = list(_direct_children(diagnostics, "optics-diagnostics-lane-values"))
        channels = []
        for lane in lane_nodes or [diagnostics]:
            rx = measured(lane, "laser-rx-optical-power-dbm")
            channels.append(selected({"lane": _integer(_direct_text(lane, "lane-index")),
                "bias_current_ma": measured(lane, "laser-bias-current"),
                "tx_power_dbm": measured(lane, "laser-output-power-dbm"),
                "rx_power_dbm": rx if rx is not None else measured(lane, "rx-signal-avg-optical-power-dbm")}))
        alarms = []
        for node in diagnostics.iter():
            if _root_name(node).endswith(("-alarm", "-warn")) and (node.text or "").strip() == "on":
                alarms.append(_root_name(node))
        values.update(channels=channels, active_alarms=sorted(set(alarms)))
        if any(channels) or "temperature_celsius" in values or "voltage_volts" in values or alarms:
            rows.append({"name": name, "optics": values})
    return {"netconf_optics": rows}


def assemble(facts):
    """Join explicit device-local references, retaining ambiguous names as gaps."""
    rows = facts.get("netconf_interfaces", [])
    chassis = [item for item in facts.get("ansible_net_chassis_inventory", []) if item.get("name") == "Chassis"]
    if len(chassis) == 1:
        for source, target in (("description", "ansible_net_model"), ("serial_number", "ansible_net_serialnum")):
            if chassis[0].get(source) and not facts.get(target):
                facts[target] = chassis[0][source]
    counts = Counter(row["name"] for row in rows)
    unique = {row["name"]: row for row in rows if counts[row["name"]] == 1}
    reported_aggregates = facts.get("netconf_aggregates", [])
    aggregate_counts = Counter(row["name"] for row in reported_aggregates)
    aggregates = {row["name"]: row for row in reported_aggregates if aggregate_counts[row["name"]] == 1}
    for row in rows:
        master = row.get("master")
        if master and row.get("parent") in unique and unique[row["parent"]].get("source_context") == row.get("source_context"):
            parent = unique[row["parent"]]
            if parent.get("master") in {None, master}:
                parent["master"] = master
        if master and aggregate_counts[master] < 2:
            aggregate = aggregates.setdefault(master, {"name": master, "members": []})
            member = row.get("parent") or row["name"]
            if member not in aggregate["members"]:
                aggregate["members"].append(member)
    for name, aggregate in aggregates.items():
        port = unique.get(name)
        if port:
            for key in ("description", "speed_mbps", "mtu", "snmp_index"):
                if key in port:
                    aggregate[key] = port[key]
            port["members"] = aggregate["members"]
        for member in aggregate["members"]:
            if member in unique and unique[member].get("master") in {None, name}:
                unique[member]["master"] = name
    if "netconf_aggregates" in facts or aggregates:
        facts["netconf_aggregates"] = [*aggregates.values(),
            *(row for row in reported_aggregates if aggregate_counts[row["name"]] > 1)]
    for observation in facts.get("netconf_optics", []):
        if observation["name"] in unique:
            unique[observation["name"]]["optics"] = observation["optics"]
    modules = facts.get("ansible_net_chassis_inventory", [])
    module_paths = Counter(module.get("path") for module in modules)
    for module in modules:
        path = module.get("path", "")
        if module_paths[path] > 1:
            continue
        match = re.search(r"FPC (\d+) / PIC (\d+) / Xcvr (\d+)$", path)
        if not match:
            continue
        candidates = [row for name, row in unique.items() if re.fullmatch(
            r"(?:ge|xe|et)-" + match[1] + "/" + match[2] + "/" + match[3], name)]
        if len(candidates) == 1 and module.get("description"):
            candidates[0]["transceiver"] = selected({"model": module["description"],
                "serial": module.get("serial_number"), "part_number": module.get("part_number"),
                "version": module.get("version")})
    return facts


PARSERS = {function.__name__: function for function in (
    parse_lacp, parse_vlans, parse_routing_engines, parse_fpc, parse_environment,
    parse_alarms, parse_uptime, parse_filesystems, parse_neighbors, parse_mac_table,
    parse_routes, parse_virtual_chassis, parse_optics,
)}
