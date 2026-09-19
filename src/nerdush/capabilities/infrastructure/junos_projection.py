"""Pure Junos inventory projection; all components, interfaces, addresses and peers."""
from __future__ import annotations
from typing import Any, Iterable
import xml.etree.ElementTree as ET

def _parse_chassis_inventory(reply: ET.Element) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for item in _elements(reply, 'chassis', 'chassis-module', 'chassis-sub-module'):
        selected = {key: value for key, value in {'name': _direct_text(item, 'name'), 'description': _direct_text(item, 'description'), 'serial_number': _direct_text(item, 'serial-number'), 'part_number': _direct_text(item, 'part-number'), 'model_number': _direct_text(item, 'model-number'), 'version': _direct_text(item, 'version')}.items() if value}
        if selected:
            result.append(selected)
    return result

def _parse_interfaces(reply: ET.Element) -> dict[str, Any]:
    names: list[str] = []
    facts: dict[str, Any] = {}
    for physical in _elements(reply, 'physical-interface'):
        _add_interface_fact(names, facts, physical)
        for logical in _direct_children(physical, 'logical-interface'):
            _add_interface_fact(names, facts, logical, parent=physical)
    if names:
        facts['ansible_interfaces'] = names
    return facts

def _add_interface_fact(names: list[str], facts: dict[str, Any], item: ET.Element, *, parent: ET.Element | None=None) -> None:
    name = _direct_text(item, 'name')
    if not name or name in names:
        return
    oper_status = _direct_text(item, 'oper-status')
    admin_status = _direct_text(item, 'admin-status')
    source = parent if parent is not None else item
    data: dict[str, Any] = {'active': oper_status == 'up', 'admin_status': admin_status, 'oper_status': oper_status, 'description': _direct_text(item, 'description') or _direct_text(source, 'description'), 'macaddress': _direct_text(source, 'current-physical-address') or _direct_text(source, 'hardware-physical-address'), 'mtu': _integer(_direct_text(source, 'mtu')), 'speed': _direct_text(source, 'speed'), 'link_type': _direct_text(source, 'link-level-type'), 'parent': _direct_text(parent, 'name') if parent is not None else None}
    addresses: list[dict[str, Any]] = []
    for candidate in _elements(item, 'ifa-local'):
        raw = (candidate.text or '').strip()
        if not raw:
            continue
        address, _, prefix = raw.partition('/')
        family = 'ipv6' if ':' in address else 'ipv4'
        entry: dict[str, Any] = {'address': address, 'family': family}
        if prefix.isdigit():
            entry['prefix_length'] = int(prefix)
        if entry not in addresses:
            addresses.append(entry)
    if addresses:
        data['addresses'] = addresses
        for family in ('ipv4', 'ipv6'):
            first = next((entry for entry in addresses if entry['family'] == family), None)
            if first is not None:
                data[family] = {key: value for key, value in first.items() if key != 'family'}
    names.append(name)
    facts[f"ansible_{name.replace('-', '_')}"] = {key: value for key, value in data.items() if value is not None}

def _parse_lldp_neighbors(reply: ET.Element) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for item in _elements(reply, 'lldp-neighbor-information'):
        selected = {key: value for key, value in {'local_interface': _first_text(item, 'lldp-local-interface'), 'parent_interface': _first_text(item, 'lldp-local-parent-interface-name'), 'remote_system': _first_text(item, 'lldp-remote-system-name'), 'remote_chassis_id': _first_text(item, 'lldp-remote-chassis-id'), 'remote_port_id': _first_text(item, 'lldp-remote-port-id'), 'remote_port_description': _first_text(item, 'lldp-remote-port-description')}.items() if value}
        if selected:
            result.append(selected)
    return result

def _root_name(element: ET.Element) -> str:
    return element.tag.rsplit('}', 1)[-1]

def _elements(element: ET.Element, *local_names: str) -> Iterable[ET.Element]:
    allowed = set(local_names)
    return (item for item in element.iter() if _root_name(item) in allowed)

def _direct_children(element: ET.Element, local_name: str) -> list[ET.Element]:
    return [child for child in element if _root_name(child) == local_name]

def _direct_text(element: ET.Element | None, local_name: str) -> str | None:
    if element is None:
        return None
    for child in element:
        if _root_name(child) == local_name and child.text:
            value = child.text.strip()
            if value:
                return value
    return None

def _first_text(element: ET.Element, local_name: str) -> str | None:
    for candidate in element.iter():
        if _root_name(candidate) == local_name and candidate.text:
            value = candidate.text.strip()
            if value:
                return value
    return None

def _integer(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None
