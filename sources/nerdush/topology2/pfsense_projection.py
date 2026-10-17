"""Translate sanitized pfSense configuration into source-backed graph records.

Configuration describes intent, never a DNS response, a running listener or a
CARP MASTER. VIPs remain separate from physical interface/asset identity.
"""
from __future__ import annotations

import ipaddress

from .records import default_declaration
from .normalization import normalize


def project_config(payload):
    """Prepare typed network/service contributions while preserving valid siblings."""
    declaration = default_declaration()
    issues = {"network": [], "services": []}

    def record(kind, value, branch="network"):
        """Use the shared schema to omit only invalid fields of a source record."""
        result = {}
        value = {key: item for key, item in value.items() if item is not None and item != ""}
        value = normalize(value, kind, declaration).value
        for key, item in value.items():
            if item is None or item == "":
                continue
            failures = declaration.check_field(kind, key, item)
            if failures:
                issues[branch].extend(f"{kind}.{failure.path}: {failure.reason}" for failure in failures)
            else:
                result[key] = item
        return result

    def integer(value):
        """Convert decimal configuration numbers without coercing bools or invalid text."""
        return int(value) if isinstance(value, str) and value.isdecimal() else value

    interfaces = {item["key"]: item.get("device") or item["key"] for item in payload.get("interfaces", [])}

    def interface(name):
        """Resolve an exact pfSense logical interface key to its reported device."""
        return interfaces.get(name, name)

    def bindings(selectors):
        """Resolve exact interface/VIP selectors while retaining original tokens."""
        devices, addresses = [], []
        for selector in selectors:
            vip = next((v for v in payload.get("virtual_ips", []) if v.get("id") and selector == "_vip" + v["id"]), None)
            if vip:
                devices.append(interface(vip.get("interface")))
                if _is_ip(vip.get("address", "")):
                    addresses.append(vip["address"])
                continue
            devices.append(interface(selector))
            row = next((v for v in payload.get("interfaces", []) if v.get("key") == selector), {})
            for key in ("address", "ipv6_address"):
                if _is_ip(row.get(key, "")):
                    addresses.append(row[key])
        return list(dict.fromkeys(devices)), list(dict.fromkeys(addresses))

    def proxy_endpoint(endpoint):
        """Resolve only uniquely configured interface-family bind tokens."""
        result = dict(endpoint)
        address = result.get("address", "")
        for suffix, key in (("_ipv4", "address"), ("_ipv6", "ipv6_address")):
            if address.endswith(suffix):
                selector = address[:-len(suffix)]
                candidates = [v[key] for v in payload.get("interfaces", [])
                              if v.get("key") == selector and _is_ip(v.get(key, ""))]
                if len(set(candidates)) == 1:
                    result["reported_address"] = address
                    result["address"] = candidates[0]
        return result

    network = {"dns_servers": []}
    for value in payload.get("system", {}).get("dns_servers", []):
        try:
            network["dns_servers"].append(str(ipaddress.ip_address(value)))
        except ValueError:
            issues["network"].append("invalid configured DNS server address")
    network["gateways"] = [record("NetworkGateway", {**item, "configured_interface": item.get("interface"),
        "interface": interface(item.get("interface"))}) for item in payload.get("gateways", [])]
    gateways = {}
    for item in network["gateways"]:
        gateways.setdefault(item.get("name"), []).append(item)
    network["configured_routes"] = []
    for item in payload.get("static_routes", []):
        candidates = gateways.get(item["gateway"], [])
        selected = candidates[0] if len(candidates) == 1 else {}
        network["configured_routes"].append(record("ConfiguredRoute", {
            "destination": item.get("network"), "reported_target": item.get("network"),
            "gateway_name": item.get("gateway"),
            "gateway": selected.get("address") if selected.get("address") and _is_ip(selected["address"]) else None,
            "interface": selected.get("interface"), "disabled": item.get("disabled"),
            "description": item.get("description"),
        }))
    network["virtual_ips"] = []
    for item in payload.get("virtual_ips", []):
        value = {**item, "prefix": integer(item.get("prefix")), "vhid": integer(item.get("vhid")),
            "advbase": integer(item.get("advbase")), "advskew": integer(item.get("advskew")),
            "configured_interface": item.get("interface"), "interface": interface(item.get("interface")),
            "reported_address": item.get("address"), "reported_prefix": item.get("prefix"),
            "shared": item.get("mode") == "carp"}
        try:
            parsed = ipaddress.ip_interface(f"{value['address']}/{value['prefix']}")
            value.update(address=str(parsed.ip), prefix=parsed.network.prefixlen)
        except ValueError:
            issues["network"].append("virtual IP has invalid address/prefix; reported values retained")
            value.pop("address", None)
            value.pop("prefix", None)
        network["virtual_ips"].append(record("VirtualIp", value))
    ha = payload.get("high_availability", {})
    network["high_availability"] = record("HighAvailability", {**ha,
        "pfsync_interface": interface(ha.get("pfsync_interface"))})

    dns = payload.get("dns", {})
    records = []
    for item in dns.get("host_records", []):
        for name in [item["name"], *item.get("aliases", [])]:
            for value in item.get("addresses", [item.get("address")]):
                try:
                    address = ipaddress.ip_address(value)
                except ValueError:
                    issues["services"].append("DNS host override has invalid address")
                    continue
                records.append(record("ConfiguredDnsRecord", {"name": name.rstrip(".").lower(),
                    "record_type": "A" if address.version == 4 else "AAAA", "value": str(address),
                    "origin": "host_override", "description": item.get("description")}, "services"))
    for item in dns.get("custom_records", []):
        records.append(record("ConfiguredDnsRecord", {"name": item.get("name", "").rstrip(".").lower(),
            "record_type": item.get("type"), "value": item.get("value"),
            "redirect_zone": item.get("wildcard"), "origin": "custom_options"}, "services"))
    dns_devices, dns_addresses = bindings(dns.get("listen_interfaces", []))
    dns_config = record("DnsConfiguration", {"unbound_enabled": dns.get("unbound_enabled"),
        "dnsmasq_enabled": dns.get("dnsmasq_enabled"), "records": records,
        "listen_interfaces": dns_devices, "listen_addresses": dns_addresses,
        "configured_listen_interfaces": dns.get("listen_interfaces", []),
        "forwarder_listen_interfaces": [interface(name) for name in dns.get("forwarder_listen_interfaces", [])],
        "domain_overrides": [record("DnsForwardZone", item, "services") for item in dns.get("domain_overrides", [])]}, "services")
    ntp_devices, ntp_addresses = bindings(payload.get("ntp", {}).get("listen_interfaces", []))
    ntp_config = record("NtpConfiguration", {**payload.get("ntp", {}),
        "listen_interfaces": ntp_devices, "listen_addresses": ntp_addresses,
        "configured_listen_interfaces": payload.get("ntp", {}).get("listen_interfaces", [])}, "services")
    proxy = payload.get("haproxy", {})
    proxy_config = record("ProxyConfiguration", {
        "enabled": proxy.get("enabled"), "carp_device": proxy.get("carp_device"),
        "frontends": [record("ProxyFrontend", {**item,
            "acls": [record("ProxyAcl", acl, "services") for acl in item.get("acls", [])],
            "actions": [record("ProxyAction", action, "services") for action in item.get("actions", [])],
            "listeners": [record("ProxyEndpoint", proxy_endpoint(endpoint), "services") for endpoint in item.get("listeners", [])]}, "services") for item in proxy.get("frontends", [])],
        "pools": [record("ProxyPool", {**item,
            "servers": [record("ProxyEndpoint", endpoint, "services") for endpoint in item.get("servers", [])]}, "services") for item in proxy.get("pools", [])],
        "resolvers": [record("ProxyResolver", item, "services") for item in proxy.get("resolvers", [])]}, "services")
    nat = payload.get("nat", {})
    firewall_config = record("FirewallConfiguration", {
        "rules": [record("FirewallRule", item, "services") for item in payload.get("firewall", {}).get("rules", [])],
        "outbound_mode": nat.get("outbound_mode"),
        "outbound_nat": [record("OutboundNatRule", item, "services") for item in nat.get("outbound_rules", [])],
        "aliases": [record("NetworkAlias", item, "services") for item in payload.get("aliases", [])]}, "services")
    services = {f"pfsense_config:{name}": {"kind": name, "source": "pfsense_config",
        "display_name": f"{name} configuration", field: value}
        for name, field, value in [("dns", "dns", dns_config), ("ntp", "ntp", ntp_config),
                                   ("haproxy", "proxy", proxy_config), ("firewall", "firewall", firewall_config)]
        if name in payload.get("source", {}).get("configured_services", [])}
    # A configured hostname/VIP is not an observed DNS answer and is never
    # inserted into Host.dns_names or attached to a remote host by this parser.
    payload.update(projected_network=network, projected_services=services,
        _branch_issues={key: list(dict.fromkeys(value)) for key, value in issues.items() if value})
    return payload


def _is_ip(value):
    """Dynamic gateway names are configuration references, never guessed IPs."""
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False
