# Build normalized topology nodes and edges from collector observations.

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import ipaddress
import json
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

from .hardware import hardware_summary
from .identity import host_fingerprint, normalize_hardware_identifier

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 3
CAUSAL_RELATIONS = {"depends_on", "hosted_on", "mounts_from", "runs_on"}
MAC_RE = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$", re.IGNORECASE)


# Produce utc now for versioned topology queries.
def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


# Build the stable id from prefix.
def stable_id(prefix: str, *parts: Any) -> str:
    body = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return f"{prefix}:{hashlib.sha256(body.encode()).hexdigest()[:20]}"


# Build the host id from name.
def host_id(name: str) -> str:
    return f"host:{name}"


# List the requested value.
def _list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if item not in (None, "")]
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return []


# Junos assigns this block to the internal Ethernet between the Routing Engine
# and the packet forwarding components, and ships it as a default martian. The
# addresses are per-chassis and identify no host, so they are dropped. The block
# is globally routable outside Junos, hence the /16: a wider mask would discard
# real public addresses.
_VENDOR_INTERNAL_IPV4_NETWORKS = (ipaddress.ip_network("128.0.0.0/16"),)


def _ip(value: Any) -> str | None:
    """Return an address permitted in canonical infrastructure data.

    Loopback names the observer rather than the observed host, so it is dropped
    for both protocol versions before any address reaches topology, projections
    or the answer.
    """

    text = str(value).strip()
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        try:
            address = ipaddress.ip_interface(text).ip
        except ValueError:
            return None
    if address.is_loopback:
        return None
    if address.version == 4 and any(
        address in network for network in _VENDOR_INTERNAL_IPV4_NETWORKS
    ):
        return None
    return str(address)


# Produce mac for versioned topology queries.
def _mac(value: Any) -> str | None:
    text = str(value or "").strip().lower().replace("-", ":")
    return text if MAC_RE.fullmatch(text) else None


# Produce labels for versioned topology queries.
def _labels(value: Any) -> dict[str, str]:
    if isinstance(value, Mapping):
        return {str(key): str(item) for key, item in value.items()}
    result: dict[str, str] = {}
    for item in _list(value):
        if ":" in item:
            key, val = item.split(":", 1)
        elif "=" in item:
            key, val = item.split("=", 1)
        else:
            key, val = item, item
        result[key.strip()] = val.strip()
    return result


# Produce criticality for versioned topology queries.
def criticality(row: Mapping[str, Any]) -> str:
    labels = _labels(row.get("labels"))
    groups = {item.lower() for item in _list(row.get("groups"))}
    candidates = [
        labels.get("criticality"),
        labels.get("Criticality"),
        labels.get("host_criticality"),
        *(labels.values()),
        *groups,
    ]
    for item in candidates:
        normalized = str(item or "").strip().lower()
        if normalized == "unmonitored":
            return "unmonitored"
        if normalized == "production":
            return "production"
    # A Check_MK-owned host is production unless Check_MK explicitly labels it
    # unmonitored.  Discovered-only assets are handled separately.
    return "production"


# Merge dict.
def _merge_dict(left: dict[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    for key, value in right.items():
        if value in (None, "", [], {}):
            continue
        if isinstance(left.get(key), dict) and isinstance(value, Mapping):
            _merge_dict(left[key], value)
        elif key not in left or left[key] in (None, "", [], {}):
            left[key] = value
        elif left[key] != value:
            conflicts = left.setdefault("_conflicts", {})
            values = conflicts.setdefault(key, [left[key]])
            if value not in values:
                values.append(value)
    return left


class GraphBuilder:
    # Initialize GraphBuilder from the supplied settings and collaborators.
    def __init__(self, generated_at: str) -> None:
        self.generated_at = generated_at
        self.nodes: dict[str, dict[str, Any]] = {}
        self.edges: dict[str, dict[str, Any]] = {}
        self.sources: dict[str, Any] = {}
        self.normalization: dict[str, Any] = {}

    # Produce node for versioned topology queries.
    def node(
        self,
        node_id: str,
        node_type: str,
        name: str,
        *,
        attributes: Mapping[str, Any] | None = None,
        aliases: Iterable[Any] = (),
        source: str,
        confidence: float = 1.0,
    ) -> dict[str, Any]:
        item = self.nodes.setdefault(
            node_id,
            {
                "id": node_id,
                "type": node_type,
                "name": name,
                "aliases": [],
                "attributes": {},
                "sources": [],
                "evidence": [],
            },
        )
        # Check_MK owns canonical host names; enrichment never overwrites them.
        if source == "checkmk_livestatus" or not item.get("name"):
            item["name"] = name
        _merge_dict(item["attributes"], dict(attributes or {}))
        for alias in [name, *aliases]:
            value = str(alias or "").strip()
            if value and value not in item["aliases"]:
                item["aliases"].append(value)
        if source not in item["sources"]:
            item["sources"].append(source)
        evidence = {
            "source": source,
            "observed_at": self.generated_at,
            "confidence": round(float(confidence), 3),
        }
        if evidence not in item["evidence"]:
            item["evidence"].append(evidence)
        return item

    # Produce edge for versioned topology queries.
    def edge(
        self,
        relation: str,
        source_id: str,
        target_id: str,
        *,
        source: str,
        directed: bool = True,
        attributes: Mapping[str, Any] | None = None,
        confidence: float = 1.0,
    ) -> None:
        # LLDP chassis aliases can collapse both endpoints to the same canonical
        # host. Such a self-loop is identity evidence, not a physical link.
        if relation == "connected_to" and source_id == target_id:
            return
        edge_id = stable_id("edge", relation, source_id, target_id, attributes or {})
        item = self.edges.setdefault(
            edge_id,
            {
                "id": edge_id,
                "relation": relation,
                "from": source_id,
                "to": target_id,
                "directed": directed,
                "causal": relation in CAUSAL_RELATIONS,
                "attributes": dict(attributes or {}),
                "sources": [],
                "evidence": [],
            },
        )
        if source not in item["sources"]:
            item["sources"].append(source)
        evidence = {
            "source": source,
            "observed_at": self.generated_at,
            "confidence": round(float(confidence), 3),
        }
        if evidence not in item["evidence"]:
            item["evidence"].append(evidence)

    # Produce graph for versioned topology queries.
    def graph(self) -> dict[str, Any]:
        nodes = [self.nodes[key] for key in sorted(self.nodes)]
        edges = [self.edges[key] for key in sorted(self.edges)]
        canonical = json.dumps(
            _structural_value({"nodes": nodes, "edges": edges}),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        digest = hashlib.sha256(canonical.encode()).hexdigest()[:16]
        return {
            "schema_version": SCHEMA_VERSION,
            "generation": f"topology-{digest}",
            "structural_hash": digest,
            "generated_at": self.generated_at,
            "edge_direction": "from depends on/runs on/is connected to to",
            "sources": self.sources,
            "summary": {
                "nodes": len(nodes),
                "edges": len(edges),
                "hosts": sum(item["type"] == "host" for item in nodes),
                "networks": sum(item["type"] == "network" for item in nodes),
                "services": sum(item["type"] == "service" for item in nodes),
                "unaccounted_hosts": sum(
                    item["type"] == "host"
                    and bool(item.get("attributes", {}).get("unaccounted"))
                    for item in nodes
                ),
            },
            "normalization": self.normalization,
            "nodes": nodes,
            "edges": edges,
        }


_VOLATILE_GRAPH_FIELDS = frozenset(
    {
        "confirmed_at",
        "finished_at",
        "generated_at",
        "last_seen",
        "observed_at",
        "started_at",
        "uptime",
    }
)


def _structural_value(value: Any) -> Any:
    """Remove observation clocks from the canonical topology checksum."""

    if isinstance(value, Mapping):
        return {
            str(key): _structural_value(item)
            for key, item in value.items()
            if str(key) not in _VOLATILE_GRAPH_FIELDS
        }
    if isinstance(value, list):
        return [_structural_value(item) for item in value]
    return value


# Produce nmap rows for versioned topology queries.
def _nmap_rows(
    snapshot: Mapping[str, Any] | None,
) -> Iterable[tuple[str, str, Mapping[str, Any]]]:
    for network in (snapshot or {}).get("networks", []):
        network_id = str(network.get("network_id") or "")
        for item in network.get("hosts", []):
            row = item.get("effective") or item.get("deep") or item.get("fast") or item
            if isinstance(row, Mapping) and _ip(row.get("ip")):
                yield network_id, str(row["ip"]), row


def _name_forms(value: Any) -> list[str]:
    """Return every lookup form one host name may be written in.

    The index is queried both with bare names and with fully qualified ones, so
    a key stored in a single form silently misses the other.
    """
    text = str(value or "").strip().rstrip(".").lower()
    if not text:
        return []
    forms = [text]
    if _ip(text) is None and "." in text:
        forms.append(text.split(".", 1)[0])
    return forms


# Produce identity index for versioned topology queries.
def _identity_index(
    nodes: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    names: dict[str, str] = {}
    ips: dict[str, str] = {}
    macs: dict[str, str] = {}
    for node_id, node in nodes.items():
        if node.get("type") != "host":
            continue
        for value in [node.get("name"), *node.get("aliases", [])]:
            for normalized in _name_forms(value):
                names.setdefault(normalized, node_id)
        attrs = node.get("attributes", {})
        for value in [attrs.get("address"), attrs.get("ansible_host")]:
            if ip := _ip(value):
                ips.setdefault(ip, node_id)
        for value in attrs.get("addresses", []):
            if ip := _ip(value):
                ips.setdefault(ip, node_id)
        for value in attrs.get("macs", []):
            if mac := _mac(value):
                macs.setdefault(mac, node_id)
    return names, ips, macs


_UNROUTABLE_ADDRESSES = frozenset({"", "0.0.0.0", "::", "0:0:0:0:0:0:0:0"})


def _is_logical_object(row: Mapping[str, Any]) -> bool:
    """Check_MK objects without a routable address are not machines.

    Passive backup alert holders and HTTP check attachments are configured with
    ``0.0.0.0``; treating them as hosts puts unreachable entries in the
    inventory and in every fleet answer.
    """
    return str(row.get("address") or "").strip() in _UNROUTABLE_ADDRESSES


# Clean serial.
def _clean_serial(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if normalize_hardware_identifier(text) else None


def _host_identity(
    facts: Mapping[str, Any], interfaces: list[dict[str, Any]]
) -> dict[str, Any]:
    """Collect identity anchors and the weaker signals kept for diagnosis.

    The asset fingerprint is anchored by one deterministic physical-interface
    MAC and strengthened by non-degenerate UUID/serial values. ``machine_id``
    and SSH host keys are kept as signals only: cloned images share them across
    distinct machines.
    """
    uuid = str(facts.get("ansible_product_uuid") or "").strip()
    host_keys = sorted(
        str(value)
        for key, value in facts.items()
        if key.startswith("ansible_ssh_host_key_") and key.endswith("_public") and value
    )
    physical_interfaces = [
        iface for iface in interfaces if iface.get("physical") and iface.get("mac")
    ]
    default_ipv4 = facts.get("ansible_default_ipv4")
    default_interface = (
        str(default_ipv4.get("interface") or "")
        if isinstance(default_ipv4, Mapping)
        else ""
    )
    preferred_mac = next(
        (
            iface.get("mac")
            for iface in physical_interfaces
            if str(iface.get("name") or "") == default_interface
        ),
        None,
    )
    serial = _clean_serial(facts.get("ansible_product_serial"))
    board_serial = _clean_serial(facts.get("ansible_board_serial"))
    chassis_serial = _clean_serial(facts.get("ansible_chassis_serial"))
    net_serial = _clean_serial(facts.get("ansible_net_serialnum"))
    fingerprint = host_fingerprint(
        physical_macs=[iface["mac"] for iface in physical_interfaces],
        preferred_mac=preferred_mac,
        product_uuid=uuid,
        serials=(serial, chassis_serial, board_serial, net_serial),
    )
    return {
        "uuid": normalize_hardware_identifier(uuid),
        "macs": fingerprint["physical_macs"],
        "serial": serial,
        "board_serial": board_serial,
        "chassis_serial": chassis_serial,
        "net_serial": net_serial,
        "fingerprint": fingerprint,
        "machine_id": facts.get("ansible_machine_id") or None,
        "host_keys": host_keys,
    }


def _host_addresses(
    facts: Mapping[str, Any], interfaces: list[dict[str, Any]]
) -> list[str]:
    """Every IPv4 address the machine reports, from any fact shape."""
    found: list[str] = []
    default = facts.get("ansible_default_ipv4")
    if isinstance(default, Mapping) and (ip := _ip(default.get("address"))):
        found.append(ip)
    for value in facts.get("ansible_all_ipv4_addresses", []) or []:
        if ip := _ip(value):
            found.append(ip)
    reachable = facts.get("ansible_locally_reachable_ips")
    if isinstance(reachable, Mapping):
        for value in reachable.get("ipv4", []) or []:
            if ip := _ip(value):
                found.append(ip)
    for iface in interfaces:
        found.extend(iface.get("ipv4_addresses", []) or [])
    return list(dict.fromkeys(found))


def _normalized_interface_address_entries(data: Mapping[str, Any]) -> list[Any]:
    """Keep structured interface addresses only when their IPv4 is admissible."""

    entries: list[Any] = []
    for value in data.get("addresses", []) or []:
        raw = value.get("address") if isinstance(value, Mapping) else value
        if _ip(raw):
            entries.append(value)
    return entries


def _interface_addresses(data: Mapping[str, Any]) -> list[str]:
    """Collect every IPv4 address carried by one interface.

    Linux facts express additional addresses as ``ipv4_secondaries``; NETCONF
    facts use ``addresses``. Reading only one form silently drops the other.
    """
    found: list[str] = []
    ipv4 = data.get("ipv4")
    if isinstance(ipv4, Mapping) and (ip := _ip(ipv4.get("address"))):
        found.append(ip)
    for secondary in data.get("ipv4_secondaries", []) or []:
        value = (
            secondary.get("address") if isinstance(secondary, Mapping) else secondary
        )
        if ip := _ip(value):
            found.append(ip)
    for value in data.get("addresses", []) or []:
        raw = value.get("address") if isinstance(value, Mapping) else value
        if ip := _ip(raw):
            found.append(ip)
    return list(dict.fromkeys(found))


def _lookup_identity(
    names: Mapping[str, str],
    ips: Mapping[str, str],
    *,
    name: Any = None,
    address: Any = None,
) -> str | None:
    """Resolve one observation to a host node by name form or by address."""
    for form in _name_forms(name):
        if hit := names.get(form):
            return hit
    if ip := _ip(address):
        return ips.get(ip)
    return None


# Check whether checkmk host.
def _is_checkmk_host(node: Mapping[str, Any]) -> bool:
    attributes = node.get("attributes", {})
    return (
        node.get("type") == "host"
        and "checkmk_livestatus" in node.get("sources", [])
        and not bool(attributes.get("unaccounted"))
    )


def _routable_ip(value: Any) -> str | None:
    """An address usable for matching: loopback is already dropped by _ip."""
    return _ip(value)


def _host_interface_identities(builder: GraphBuilder) -> dict[str, dict[str, set[str]]]:
    """Collect host and interface identifiers after inventory enrichment."""

    identities: dict[str, dict[str, set[str]]] = {}
    for node_id, node in builder.nodes.items():
        if node.get("type") != "host":
            continue
        attributes = node.get("attributes", {})
        identity = attributes.get("identity") or {}
        identities[node_id] = {
            "ips": {
                address
                for value in (
                    attributes.get("address"),
                    attributes.get("ansible_host"),
                    *attributes.get("addresses", []),
                )
                if (address := _routable_ip(value))
            },
            "macs": {
                mac
                for value in (*attributes.get("macs", []), *identity.get("macs", []))
                if (mac := _mac(value))
            },
            "uuids": {
                str(identity["uuid"]).lower() for _ in (0,) if identity.get("uuid")
            },
            "serials": {
                str(value).lower() for value in (identity.get("net_serial"),) if value
            },
        }
    owners = {
        str(edge.get("from")): str(edge.get("to"))
        for edge in builder.edges.values()
        if edge.get("relation") == "part_of"
    }
    for interface_id, host_id_value in owners.items():
        interface = builder.nodes.get(interface_id, {})
        if interface.get("type") != "interface" or host_id_value not in identities:
            continue
        attributes = interface.get("attributes", {})
        if attributes.get("physical") and (mac := _mac(attributes.get("mac"))):
            identities[host_id_value]["macs"].add(mac)
        for value in (
            attributes.get("ipv4"),
            attributes.get("addresses"),
            attributes.get("ipv4_addresses"),
        ):
            if isinstance(value, list):
                for item in value:
                    candidate = (
                        item.get("address") if isinstance(item, Mapping) else item
                    )
                    if address := _routable_ip(candidate):
                        identities[host_id_value]["ips"].add(address)
            elif address := _routable_ip(value):
                identities[host_id_value]["ips"].add(address)
    return identities


def _unique_index(
    values_by_host: Mapping[str, Mapping[str, set[str]]], field: str
) -> dict[str, str]:
    """Index only identity values that name exactly one canonical host."""

    candidates: dict[str, set[str]] = {}
    for node_id, values in values_by_host.items():
        for value in values.get(field, set()):
            candidates.setdefault(value, set()).add(node_id)
    return {
        value: next(iter(node_ids))
        for value, node_ids in candidates.items()
        if len(node_ids) == 1
    }


def _verified_observation_indexes(
    builder: GraphBuilder,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return unambiguous authenticated IP and physical-MAC indexes.

    A raw scan may enrich a confirmed asset, but it may not create an asset or
    use a DNS name as proof of identity.  IP attachment therefore uses only
    addresses reported by authenticated facts.  Physical MACs remain a strong
    identity anchor when present on both sides.
    """

    values: dict[str, dict[str, set[str]]] = {}
    for node_id, node in builder.nodes.items():
        if node.get("type") != "host":
            continue
        attributes = node.get("attributes") or {}
        identity = attributes.get("identity") or {}
        values[node_id] = {
            "ips": {
                address
                for item in identity.get("verified_ips", [])
                if (address := _routable_ip(item))
            },
            "macs": {
                mac
                for item in identity.get("macs", [])
                if (mac := _mac(item))
            },
        }
    return _unique_index(values, "ips"), _unique_index(values, "macs")


def _apply_nmap_observations(
    builder: GraphBuilder, snapshot: Mapping[str, Any] | None
) -> int:
    """Attach raw Nmap evidence to confirmed assets and return unresolved count."""

    verified_ips, physical_macs = _verified_observation_indexes(builder)
    unresolved = 0
    for network_id, ip, row in _nmap_rows(snapshot):
        hid = verified_ips.get(ip)
        if not hid and (mac := _mac(row.get("mac"))):
            hid = physical_macs.get(mac)
        if not hid or hid not in builder.nodes:
            unresolved += 1
            continue

        hostnames = _list(row.get("hostnames"))
        if row.get("hostname") and str(row.get("hostname")) not in hostnames:
            hostnames.insert(0, str(row.get("hostname")))
        builder.node(
            hid,
            "host",
            builder.nodes[hid]["name"],
            attributes={
                "nmap_observations": {
                    ip: {
                        "network_id": network_id,
                        "status": row.get("status"),
                        "hostnames": hostnames,
                        "os": row.get("os"),
                        "uptime": row.get("uptime"),
                        "distance": row.get("distance"),
                    }
                }
            },
            aliases=hostnames,
            source="nmap",
            confidence=0.9,
        )
        for port in row.get("ports", []):
            if not isinstance(port, Mapping) or str(port.get("state")) != "open":
                continue
            protocol = str(port.get("protocol") or "tcp")
            number = int(port.get("port") or port.get("portid") or 0)
            service_data = port.get("service")
            if not isinstance(service_data, Mapping):
                service_data = {"name": service_data} if service_data else {}
            endpoint_name = str(service_data.get("name") or f"{protocol}/{number}")
            sid = stable_id("endpoint", hid, protocol, number)
            builder.node(
                sid,
                "service",
                endpoint_name,
                attributes={
                    "service_kind": "network_endpoint",
                    "protocol": protocol,
                    "port": number,
                    "product": service_data.get("product"),
                    "version": service_data.get("version"),
                },
                source="nmap",
            )
            builder.edge("runs_on", sid, hid, source="nmap", confidence=0.9)
    return unresolved


def _apply_service_probes(
    builder: GraphBuilder,
    probes: Mapping[str, Mapping[str, Any]],
) -> int:
    """Attach bounded reachability probes only to an existing asset."""

    names, ips, _ = _identity_index(builder.nodes)
    unresolved = 0
    for probe_name, probe in probes.items():
        address = _ip(probe.get("address"))
        hid = _lookup_identity(names, ips, name=probe_name, address=address)
        if not hid:
            unresolved += 1
            continue
        builder.node(
            hid,
            "host",
            builder.nodes[hid]["name"],
            attributes={
                "probes": {
                    key: dict(value)
                    for key, value in probe.items()
                    if key in {"snmp", "checkmk_agent", "netconf"}
                    and isinstance(value, Mapping)
                }
            },
            source="service_probes",
        )
        netconf = probe.get("netconf")
        if isinstance(netconf, Mapping) and netconf.get("available"):
            number = int(netconf.get("port") or 830)
            sid = stable_id("endpoint", hid, "tcp", number)
            builder.node(
                sid,
                "service",
                "netconf-ssh",
                attributes={
                    "service_kind": "network_endpoint",
                    "protocol": "tcp",
                    "port": number,
                },
                source="service_probes",
            )
            builder.edge("runs_on", sid, hid, source="service_probes", confidence=1.0)
    return unresolved


# Build the network id from value.
def _network_id(value: Any) -> str:
    return f"network:{str(value or '').strip()}"


def _add_configured_networks(
    builder: GraphBuilder, networks: Iterable[Mapping[str, Any]]
) -> dict[str, ipaddress.IPv4Network]:
    """Create trusted network objects from the explicit discovery config."""

    parsed: dict[str, ipaddress.IPv4Network] = {}
    for row in networks:
        network_id = str(row.get("id") or row.get("network_id") or "").strip()
        if not network_id:
            continue
        try:
            cidr = ipaddress.ip_network(str(row.get("cidr") or ""), strict=False)
        except ValueError:
            logger.warning("TOPOLOGY_NETWORK_CONFIG_INVALID id=%s", network_id)
            continue
        if cidr.version != 4:
            continue
        parsed[network_id] = cidr
        name = str(row.get("name") or network_id).strip() or network_id
        dns_servers = [
            address
            for value in row.get("dns_servers", []) or []
            if (address := _ip(value))
        ]
        builder.node(
            _network_id(network_id),
            "network",
            name,
            attributes={
                "network_id": network_id,
                "cidr": str(cidr),
                "role_hint": row.get("role_hint"),
                "dns_servers": dns_servers,
                "declaration": "configured",
                "data_access": {
                    "tool": "run_network_diagnostics",
                    "arguments": {
                        "operation": "discover",
                        "network_id": network_id,
                    },
                    "data_path": "network.discovery",
                },
            },
            aliases=[network_id, str(cidr)],
            source="network_config",
        )
    return parsed


def _connect_configured_networks(
    builder: GraphBuilder, networks: Mapping[str, ipaddress.IPv4Network]
) -> None:
    """Connect canonical hosts to every configured network they inhabit."""

    host_ips: dict[str, set[str]] = {}
    verified_ips: dict[str, set[str]] = {}
    for node_id, values in _host_interface_identities(builder).items():
        host_ips[node_id] = set(values.get("ips", set()))
        node = builder.nodes.get(node_id, {})
        identity = (node.get("attributes") or {}).get("identity") or {}
        verified_ips[node_id] = {
            address
            for value in identity.get("verified_ips", [])
            if (address := _routable_ip(value))
        }

    for host_id_value, addresses in host_ips.items():
        for network_id, cidr in networks.items():
            matched = sorted(
                address
                for address in addresses
                if ipaddress.ip_address(address) in cidr
            )
            if not matched:
                continue
            verified = sorted(set(matched) & verified_ips.get(host_id_value, set()))
            builder.edge(
                "member_of_network",
                host_id_value,
                _network_id(network_id),
                source="network_config",
                attributes={
                    "addresses": matched,
                    "identity_status": "verified" if verified else "declared",
                    "verified_addresses": verified,
                    "causal_evidence": False,
                },
            )

    unique_ips = _unique_index(
        {
            node_id: {"ips": addresses}
            for node_id, addresses in host_ips.items()
        },
        "ips",
    )
    for network_id in networks:
        network = builder.nodes.get(_network_id(network_id), {})
        dns_servers = (network.get("attributes") or {}).get("dns_servers", [])
        for address in dns_servers:
            if target := unique_ips.get(str(address)):
                builder.edge(
                    "uses_dns_server",
                    _network_id(network_id),
                    target,
                    source="network_config",
                    attributes={"address": address, "causal_evidence": False},
                )


def _finalize_host_statuses(builder: GraphBuilder) -> None:
    """Derive orthogonal identity, monitoring, access and inventory states."""

    for node in builder.nodes.values():
        if node.get("type") != "host":
            continue
        attributes = node.setdefault("attributes", {})
        sources = {str(value) for value in node.get("sources", [])}
        identity = attributes.setdefault("identity", {})
        fingerprint = identity.get("fingerprint") or {}
        identity["status"] = (
            "verified" if fingerprint.get("status") == "verified" else "declared"
        )
        if "checkmk_livestatus" in sources:
            monitoring_status = "active"
        elif "checkmk_config" in sources:
            monitoring_status = str(
                (attributes.get("monitoring") or {}).get("status") or "disabled"
            )
        elif (
            isinstance(builder.sources.get("checkmk_config"), Mapping)
            and builder.sources["checkmk_config"].get("state") == "completed"
        ):
            monitoring_status = "not_configured"
        elif (
            isinstance(builder.sources.get("checkmk"), Mapping)
            and builder.sources["checkmk"].get("state") == "completed"
        ):
            # Livestatus proves that monitoring is not active for this asset,
            # but cannot distinguish an intentionally disabled Check_MK object
            # from one that has no Check_MK configuration at all.
            monitoring_status = "inactive"
        else:
            # Absence from Livestatus cannot distinguish an intentionally
            # disabled Check_MK object from a host not configured there.
            monitoring_status = "unknown"
        monitoring = attributes.get("monitoring")
        if not isinstance(monitoring, dict):
            monitoring = {}
        monitoring["status"] = monitoring_status
        if monitoring_status == "inactive":
            monitoring["configuration_status"] = "unknown"
        attributes["monitoring"] = monitoring
        if sources.intersection({"ansible_facts", "openssh_netconf", "pfsense_config"}):
            access_status = "authenticated"
        elif sources.intersection({"service_probes", "nmap"}):
            access_status = "reachable"
        else:
            access_status = "unknown"
        attributes["access"] = {"status": access_status}
        attributes["inventory"] = {
            "status": (
                "complete"
                if sources.intersection(
                    {"ansible_facts", "openssh_netconf", "pfsense_config"}
                )
                else "partial"
            )
        }
        # Compatibility only. New code must use the four explicit dimensions.
        attributes["unaccounted"] = False


def _rewire_host_edges(builder: GraphBuilder, old_id: str, new_id: str) -> None:
    """Move evidence edges from a reconciled observation to its host."""

    existing = list(builder.edges.values())
    builder.edges.clear()
    for edge in existing:
        source_id = new_id if edge.get("from") == old_id else str(edge.get("from"))
        target_id = new_id if edge.get("to") == old_id else str(edge.get("to"))
        evidence = {
            str(item.get("source")): float(item.get("confidence", 1.0))
            for item in edge.get("evidence", [])
            if isinstance(item, Mapping) and item.get("source")
        }
        for source in edge.get("sources", []):
            builder.edge(
                str(edge.get("relation")),
                source_id,
                target_id,
                source=str(source),
                directed=bool(edge.get("directed", True)),
                attributes=edge.get("attributes", {}),
                confidence=evidence.get(str(source), 1.0),
            )


_IDENTITY_FIELDS = ("uuids", "serials", "macs", "ips")


def _same_machine(left: Mapping[str, set[str]], right: Mapping[str, set[str]]) -> bool:
    """Decide identity by the strongest anchor both sides actually carry.

    Hardware UUID and NETCONF serial are decisive. Physical MACs come next and
    also cross-check the UUID: a placeholder UUID shared by unrelated machines
    would otherwise merge them. Addresses are the weakest and only used when no
    stronger anchor exists on either side.
    """
    for field in _IDENTITY_FIELDS:
        mine = left.get(field) or set()
        theirs = right.get(field) or set()
        if not mine or not theirs:
            continue
        return bool(mine & theirs)
    return False


def _reconcile_unaccounted_observations(builder: GraphBuilder) -> None:
    """Attach Nmap observations to a unique Check_MK host after facts arrive."""

    identities = _host_interface_identities(builder)
    for node_id, node in list(builder.nodes.items()):
        attributes = node.get("attributes", {})
        if node.get("type") != "host" or not bool(attributes.get("unaccounted")):
            continue
        observed = identities.get(node_id) or {}
        candidates = [
            candidate_id
            for candidate_id, candidate in builder.nodes.items()
            if _is_checkmk_host(candidate)
            and _same_machine(observed, identities.get(candidate_id) or {})
        ]
        if len(candidates) != 1:
            if candidates:
                logger.info(
                    "TOPOLOGY_RECONCILE_AMBIGUOUS node=%s candidates=%d",
                    node_id,
                    len(candidates),
                )
            continue
        canonical_id = candidates[0]
        retained = dict(attributes)
        for key in (
            "address",
            "criticality",
            "unaccounted",
            "discovery_network",
            "macs",
        ):
            retained.pop(key, None)
        builder.node(
            canonical_id,
            "host",
            builder.nodes[canonical_id]["name"],
            attributes=retained,
            aliases=node.get("aliases", []),
            source="nmap",
            confidence=0.9,
        )
        _rewire_host_edges(builder, node_id, canonical_id)
        builder.nodes.pop(node_id, None)


def _replace_node_references(value: Any, node_ids: Mapping[str, str]) -> Any:
    """Rewrite exact node-id references inside canonical attributes."""

    if isinstance(value, Mapping):
        return {
            str(key): _replace_node_references(item, node_ids)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_replace_node_references(item, node_ids) for item in value]
    if isinstance(value, str):
        return node_ids.get(value, value)
    return value


def _canonical_node_order(node: Mapping[str, Any]) -> tuple[int, int, str]:
    """Prefer authoritative Check_MK names while merging identity aliases."""

    attributes = node.get("attributes") or {}
    authoritative = "checkmk_livestatus" in node.get("sources", []) and not bool(
        attributes.get("unaccounted")
    )
    return (
        0 if authoritative else 1,
        0 if node.get("type") == "host" else 1,
        str(node.get("name") or node.get("id") or "").casefold(),
    )


def _owned_node_id(node: Mapping[str, Any], canonical_owner: str) -> str | None:
    """Return a host-independent id for directly owned repeatable objects."""

    node_type = str(node.get("type") or "")
    attributes = node.get("attributes") or {}
    if node_type == "interface":
        return stable_id("interface", canonical_owner, node.get("name"))
    if node_type == "service":
        return stable_id(
            "service",
            canonical_owner,
            attributes.get("service_kind"),
            node.get("name"),
            attributes.get("protocol"),
            attributes.get("port"),
            attributes.get("address"),
        )
    return None


def _canonicalize_asset_ids(builder: GraphBuilder) -> None:
    """Promote verified fingerprints to asset ids and deduplicate observations.

    Hosts without a usable physical MAC deliberately keep their existing ids.
    They remain queryable and carry an explicit insufficient fingerprint; the
    normalizer never drops an observation merely because identity is incomplete.
    """

    node_ids: dict[str, str] = {}
    for node_id, node in builder.nodes.items():
        if node.get("type") != "host":
            continue
        attributes = node.get("attributes") or {}
        identity = attributes.get("identity") or {}
        fingerprint = identity.get("fingerprint") or {}
        digest = (
            str(fingerprint.get("value") or "").strip().lower()
            if fingerprint.get("status") == "verified"
            else ""
        )
        if digest:
            node_ids[node_id] = f"asset:sha256:{digest}"

    # Rekey repeatable children after their owner changes. This prevents two
    # aliases for one machine from leaving duplicate eth0 or tcp/22 objects.
    direct_owners: dict[str, set[str]] = {}
    for edge in builder.edges.values():
        if edge.get("relation") not in {"part_of", "runs_on", "hosted_on"}:
            continue
        source_id = str(edge.get("from") or "")
        target_id = str(edge.get("to") or "")
        if target_id in node_ids:
            direct_owners.setdefault(source_id, set()).add(node_ids[target_id])
    for old_id, owners in direct_owners.items():
        if len(owners) != 1 or old_id not in builder.nodes:
            continue
        if new_id := _owned_node_id(builder.nodes[old_id], next(iter(owners))):
            node_ids[old_id] = new_id

    if not node_ids:
        return

    grouped: dict[str, list[dict[str, Any]]] = {}
    for old_id, raw_node in builder.nodes.items():
        grouped.setdefault(node_ids.get(old_id, old_id), []).append(
            copy.deepcopy(raw_node)
        )

    merged_nodes: dict[str, dict[str, Any]] = {}
    for canonical_id, candidates in grouped.items():
        ordered = sorted(candidates, key=_canonical_node_order)
        merged = ordered[0]
        merged["id"] = canonical_id
        for candidate in ordered[1:]:
            _merge_dict(
                merged.setdefault("attributes", {}), candidate.get("attributes", {})
            )
            for key in ("aliases", "sources", "evidence"):
                target = merged.setdefault(key, [])
                for value in candidate.get(key, []):
                    if value not in target:
                        target.append(value)
            candidate_name = str(candidate.get("name") or "").strip()
            if candidate_name and candidate_name not in merged.setdefault(
                "aliases", []
            ):
                merged["aliases"].append(candidate_name)

        if merged.get("type") == "host" and canonical_id.startswith("asset:sha256:"):
            attributes = merged.setdefault("attributes", {})
            attributes["asset_id"] = canonical_id
            identity = attributes.setdefault("identity", {})
            legacy_ids = sorted(
                {
                    str(candidate.get("id"))
                    for candidate in candidates
                    if candidate.get("id") and candidate.get("id") != canonical_id
                }
            )
            if legacy_ids:
                identity["legacy_node_ids"] = legacy_ids
        merged["attributes"] = _replace_node_references(
            merged.get("attributes", {}), node_ids
        )
        merged_nodes[canonical_id] = merged

    old_edges = list(builder.edges.values())
    builder.nodes = merged_nodes
    builder.edges = {}
    for edge in old_edges:
        source_id = node_ids.get(str(edge.get("from")), str(edge.get("from")))
        target_id = node_ids.get(str(edge.get("to")), str(edge.get("to")))
        if source_id not in builder.nodes or target_id not in builder.nodes:
            continue
        confidence_by_source = {
            str(item.get("source")): float(item.get("confidence", 1.0))
            for item in edge.get("evidence", [])
            if isinstance(item, Mapping) and item.get("source")
        }
        for source in edge.get("sources", []):
            builder.edge(
                str(edge.get("relation")),
                source_id,
                target_id,
                source=str(source),
                directed=bool(edge.get("directed", True)),
                attributes=_replace_node_references(
                    edge.get("attributes", {}), node_ids
                ),
                confidence=confidence_by_source.get(str(source), 1.0),
            )


# Produce nvdct parts for versioned topology queries.
def _nvdct_parts(connection: Any) -> tuple[Any, Any, dict[str, Any]] | None:
    if not isinstance(connection, list):
        return None
    if (
        len(connection) >= 2
        and isinstance(connection[0], (str, list))
        and isinstance(connection[1], (str, list))
    ):
        return (
            connection[0],
            connection[1],
            connection[2]
            if len(connection) > 2 and isinstance(connection[2], dict)
            else {},
        )
    if connection and isinstance(connection[0], list) and len(connection[0]) >= 2:
        return (
            connection[0][0],
            connection[0][1],
            connection[1]
            if len(connection) > 1 and isinstance(connection[1], dict)
            else {},
        )
    return None


# Produce endpoint for versioned topology queries.
def _endpoint(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value:
        return str(value[0])
    return None


# Produce nvdct owner for versioned topology queries.
def _nvdct_owner(
    object_id: str,
    obj: Mapping[str, Any],
    names: Mapping[str, str],
    ips: Mapping[str, str],
    macs: Mapping[str, str],
) -> str | None:
    link = obj.get("link")
    core = link.get("core") if isinstance(link, Mapping) else None
    if isinstance(core, str):
        return names.get(core.lower().split(".", 1)[0]) or host_id(core)
    if isinstance(core, list) and core:
        return names.get(str(core[0]).lower().split(".", 1)[0]) or host_id(str(core[0]))
    values = [object_id, obj.get("name")]
    for value in values:
        if (ip := _ip(value)) and ip in ips:
            return ips[ip]
        if (mac := _mac(value)) and mac in macs:
            return macs[mac]
        normalized = str(value or "").lower().split(".", 1)[0].split("@", 1)[0]
        if normalized in names:
            return names[normalized]
    return None


def build_canonical_graph(
    *,
    checkmk: Mapping[str, Any],
    checkmk_config: Mapping[str, Any] | None = None,
    configured_networks: Iterable[Mapping[str, Any]] = (),
    nmap: Mapping[str, Any] | None = None,
    nvdct: Mapping[str, Any] | None = None,
    inventory_hosts: Mapping[str, Mapping[str, Any]] | None = None,
    ansible_facts: Mapping[str, Mapping[str, Any]] | None = None,
    service_probes: Mapping[str, Mapping[str, Any]] | None = None,
    pfsense_configs: Mapping[str, Mapping[str, Any]] | None = None,
    source_status: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile trusted declarations and authenticated facts into one graph.

    Check_MK owns monitoring state, not physical identity. Raw network
    observations may enrich a confirmed asset but cannot create host nodes.
    """
    generated_at = utc_now()
    builder = GraphBuilder(generated_at)
    builder.sources = dict(source_status or {})
    parsed_networks = _add_configured_networks(builder, configured_networks)

    for row in checkmk.get("hosts", []):
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        hid = host_id(name)
        builder.node(
            hid,
            "logical_object" if _is_logical_object(row) else "host",
            name,
            attributes={
                "canonical_name": name,
                "display_name": row.get("display_name") or name,
                "address": _ip(row.get("address")) or row.get("address"),
                "criticality": criticality(row),
                "unaccounted": False,
                "checkmk_groups": _list(row.get("groups")),
                "checkmk_labels": _labels(row.get("labels")),
            },
            aliases=[row.get("display_name"), _ip(row.get("address"))],
            source="checkmk_livestatus",
        )
        for parent in _list(row.get("parents")):
            parent_id = host_id(parent)
            if parent_id not in builder.nodes:
                builder.node(
                    parent_id,
                    "host",
                    parent,
                    source="checkmk_livestatus",
                    confidence=0.8,
                )
            builder.edge(
                "reachability_parent",
                hid,
                parent_id,
                source="checkmk_livestatus",
                attributes={"causal_evidence": False},
            )

    for row in (checkmk_config or {}).get("hosts", []):
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        hid = host_id(name)
        configured_aliases = _list(row.get("aliases"))
        configured_addresses = [
            address
            for value in row.get("addresses", []) or []
            if (address := _ip(value))
        ]
        status = str(row.get("status") or "disabled").strip().lower()
        if status not in {"active", "disabled"}:
            status = "disabled"
        builder.node(
            hid,
            "host",
            name,
            attributes={
                "canonical_name": name,
                "display_name": row.get("display_name") or name,
                "criticality": str(row.get("criticality") or "unmonitored"),
                "monitoring": {
                    "status": status,
                    "configured_aliases": configured_aliases,
                    "configured_addresses": configured_addresses,
                },
                "checkmk_groups": _list(row.get("groups")),
                "checkmk_labels": _labels(row.get("labels")),
            },
            aliases=[row.get("display_name")],
            source="checkmk_config",
        )

    # Merge the trusted Git inventory, retaining only non-secret variables.
    names, ips, macs = _identity_index(builder.nodes)
    for inventory_name, variables in (inventory_hosts or {}).items():
        ip = _ip(variables.get("ansible_host"))
        hid = _lookup_identity(names, ips, name=inventory_name, address=ip)
        if not hid:
            hid = host_id(str(inventory_name))
            builder.node(
                hid,
                "host",
                str(inventory_name),
                attributes={
                    "canonical_name": str(inventory_name),
                    "criticality": "unmonitored",
                },
                source="ansible_inventory",
                confidence=1.0,
            )
        builder.node(
            hid,
            "host",
            builder.nodes[hid]["name"],
            attributes={
                "ansible": dict(variables),
                "ansible_host": ip,
                "ansible_inventory_name": str(inventory_name),
            },
            aliases=[inventory_name, ip],
            source="ansible_inventory",
        )

    names, ips, macs = _identity_index(builder.nodes)
    unresolved_facts = 0
    for fact_name, facts in (ansible_facts or {}).items():
        default_ipv4 = facts.get("ansible_default_ipv4", {})
        fact_ip = (
            _ip(default_ipv4.get("address"))
            if isinstance(default_ipv4, Mapping)
            else None
        )
        hid = _lookup_identity(names, ips, name=fact_name, address=fact_ip)
        fact_source = (
            "openssh_netconf" if facts.get("ansible_net_system") else "ansible_facts"
        )
        interfaces: list[dict[str, Any]] = []
        for iface in facts.get("ansible_interfaces", []):
            data = facts.get(f"ansible_{str(iface).replace('-', '_')}", {})
            if not isinstance(data, Mapping):
                continue
            ipv4 = data.get("ipv4", {})
            attrs = {
                "name": iface,
                "mac": _mac(data.get("macaddress")),
                "ipv4": _ip(ipv4.get("address")) if isinstance(ipv4, Mapping) else None,
                "ipv6": (
                    _ip(data.get("ipv6", {}).get("address"))
                    if isinstance(data.get("ipv6"), Mapping)
                    else None
                ),
                "addresses": _normalized_interface_address_entries(data),
                "ipv4_addresses": _interface_addresses(data),
                # Only explicit hardware evidence qualifies a NIC for host
                # identity. Interface names and link types are not sufficient:
                # bridges, bonds, VLANs and hypervisor TAPs commonly look like
                # Ethernet while remaining software-defined.
                "physical": bool(data.get("physical") or data.get("pciid")),
                "driver": data.get("module"),
                "active": data.get("active"),
                "admin_status": data.get("admin_status"),
                "oper_status": data.get("oper_status"),
                "mtu": data.get("mtu"),
                "speed": data.get("speed"),
                "description": data.get("description"),
                "parent": data.get("parent"),
                "link_type": data.get("link_type"),
            }
            interfaces.append(attrs)

        identity = _host_identity(facts, interfaces)
        addresses = _host_addresses(facts, interfaces)
        identity["verified_ips"] = addresses
        if not hid:
            fingerprint = identity.get("fingerprint") or {}
            if fingerprint.get("status") != "verified":
                unresolved_facts += 1
                continue
            hid = host_id(str(fact_name))
            builder.node(
                hid,
                "host",
                str(fact_name),
                attributes={
                    "canonical_name": str(fact_name),
                    "criticality": "unmonitored",
                },
                aliases=[facts.get("ansible_hostname"), facts.get("ansible_fqdn")],
                source=fact_source,
                confidence=1.0,
            )

        for attrs in interfaces:
            iface = str(attrs.get("name") or "")
            attrs["owner"] = hid
            iface_id = stable_id("interface", hid, iface)
            builder.node(
                iface_id,
                "interface",
                iface,
                attributes=attrs,
                source=fact_source,
            )
            builder.edge("part_of", iface_id, hid, source=fact_source)
        collected_hardware = hardware_summary(facts)
        builder.node(
            hid,
            "host",
            builder.nodes[hid]["name"],
            attributes={
                "facts": {
                    "system": facts.get("ansible_system")
                    or facts.get("ansible_net_system"),
                    "fqdn": facts.get("ansible_fqdn")
                    or facts.get("ansible_net_hostname"),
                    "distribution": facts.get("ansible_distribution")
                    or ("Junos" if facts.get("ansible_net_system") else None),
                    "distribution_version": facts.get("ansible_distribution_version")
                    or facts.get("ansible_net_version"),
                    "kernel": facts.get("ansible_kernel"),
                    "architecture": facts.get("ansible_architecture"),
                    "model": facts.get("ansible_net_model")
                    or facts.get("ansible_product_name"),
                    "serial_number": facts.get("ansible_net_serialnum")
                    or facts.get("ansible_product_serial"),
                    "hardware_inventory_available": True,
                    "hardware": collected_hardware,
                    "image": facts.get("ansible_net_image"),
                    "virtualization_role": facts.get("ansible_virtualization_role"),
                    "virtualization_type": facts.get("ansible_virtualization_type"),
                    "processor_vcpus": facts.get("ansible_processor_vcpus"),
                    "memory_mb": facts.get("ansible_memtotal_mb"),
                    "chassis_inventory": facts.get("ansible_net_chassis_inventory", []),
                    "uptime": facts.get("ansible_net_uptime"),
                    "collector_warnings": facts.get(
                        "ansible_net_discovery_warnings", []
                    ),
                },
                "identity": identity,
                "addresses": addresses,
                "macs": [
                    iface["mac"]
                    for iface in interfaces
                    if iface.get("physical") and iface.get("mac")
                ],
                "inventory_counts": {
                    "interfaces": len(interfaces),
                    "lldp_neighbors": len(facts.get("ansible_net_neighbors", [])),
                    "chassis_components": len(
                        facts.get("ansible_net_chassis_inventory", [])
                    ),
                    "storage_devices": collected_hardware.get("storage_devices", 0),
                },
            },
            aliases=[facts.get("ansible_hostname"), facts.get("ansible_fqdn")],
            source=fact_source,
        )

        # NETCONF LLDP evidence augments the canonical topology even when NVDCT
        # does not yet know the link. Unknown peers stay external and therefore
        # do not inflate the unaccounted-host count.
        names, _, macs = _identity_index(builder.nodes)
        interface_ids = {
            str(item.get("name")): stable_id("interface", hid, item.get("name"))
            for item in interfaces
            if item.get("name")
        }
        for neighbor in facts.get("ansible_net_neighbors", []):
            if not isinstance(neighbor, Mapping):
                continue
            remote_name = str(neighbor.get("remote_system") or "").strip()
            remote_chassis = _mac(neighbor.get("remote_chassis_id"))
            remote_id = names.get(remote_name.lower()) if remote_name else None
            if not remote_id and remote_chassis:
                remote_id = macs.get(remote_chassis)
            if not remote_id:
                identity = remote_chassis or remote_name
                if not identity:
                    continue
                remote_id = stable_id("external", "netconf-lldp", identity.lower())
                builder.node(
                    remote_id,
                    "external",
                    remote_name or remote_chassis or "unknown-lldp-peer",
                    attributes={"lldp_chassis_id": remote_chassis},
                    aliases=[remote_name, remote_chassis],
                    source=fact_source,
                    confidence=0.85,
                )
            local_interface = str(neighbor.get("local_interface") or "").strip()
            source_id = interface_ids.get(local_interface, hid)
            builder.edge(
                "connected_to",
                source_id,
                remote_id,
                source=fact_source,
                directed=False,
                attributes={
                    "local_interface": local_interface or None,
                    "remote_port": neighbor.get("remote_port_id"),
                    "remote_port_description": neighbor.get("remote_port_description"),
                    "causal_evidence": False,
                },
                confidence=0.9,
            )

    # Raw Nmap rows are source observations, never host declarations. Attach
    # them only after authenticated facts have established a unique identity.
    unresolved_nmap = _apply_nmap_observations(builder, nmap)
    unresolved_probes = _apply_service_probes(builder, service_probes or {})
    builder.normalization["unresolved_observations"] = {
        "nmap": unresolved_nmap,
        "ansible_facts": unresolved_facts,
        "service_probes": unresolved_probes,
        "storage": "source_scoped_raw",
    }

    # pfSense configuration is retained as a normalized document outside the
    # graph. The canonical graph receives only the operationally meaningful
    # control-plane projection plus public facade/data-path metadata.
    names, ips, _ = _identity_index(builder.nodes)
    for config_name, config in (pfsense_configs or {}).items():
        system = config.get("system", {})
        configured_name = str(system.get("hostname") or config_name)
        hid = _lookup_identity(names, ips, name=config_name) or _lookup_identity(
            names, ips, name=configured_name
        )
        if not hid:
            hid = host_id(configured_name)
            builder.node(
                hid,
                "host",
                configured_name,
                attributes={"criticality": "production", "unaccounted": False},
                aliases=[config_name],
                source="pfsense_config",
            )
        builder.node(
            hid,
            "host",
            builder.nodes[hid]["name"],
            attributes={
                "facts": {
                    "system": "FreeBSD",
                    "distribution": "pfSense",
                    "fqdn": ".".join(
                        part for part in (configured_name, system.get("domain")) if part
                    ),
                },
                "pfsense": {
                    "summary": config.get("summary", {}),
                    "config_sha256": config.get("source", {}).get("config_sha256"),
                    "high_availability": config.get("high_availability", {}),
                    "data_access": {
                        "tool": "inspect_infrastructure",
                        "arguments": {
                            "targets": config_name,
                            "sections": "configuration",
                        },
                        "data_paths": sorted(
                            f"pfsense.configuration.{key}"
                            for key in config
                            if key not in {"schema", "source"}
                        ),
                    },
                },
            },
            aliases=[config_name, configured_name],
            source="pfsense_config",
        )

        dns_id = stable_id("service", hid, "dns")
        builder.node(
            dns_id,
            "service",
            f"DNS resolver on {configured_name}",
            attributes={
                "service_kind": "dns_resolver",
                "host_records": len(config.get("dns", {}).get("host_records", [])),
                "domain_overrides": len(
                    config.get("dns", {}).get("domain_overrides", [])
                ),
            },
            source="pfsense_config",
        )
        builder.edge("runs_on", dns_id, hid, source="pfsense_config")

        vip_ids: dict[str, str] = {}
        for vip in config.get("virtual_ips", []):
            address = _ip(vip.get("address"))
            if not address:
                continue
            vip_id = stable_id("vip", address)
            vip_ids[address] = vip_id
            builder.node(
                vip_id,
                "service",
                address,
                attributes={
                    "service_kind": "virtual_ip",
                    "address": address,
                    "mode": vip.get("mode"),
                    "interface": vip.get("interface"),
                    "description": vip.get("description"),
                },
                aliases=[address],
                source="pfsense_config",
            )
            builder.edge("hosted_on", vip_id, hid, source="pfsense_config")

        pool_ids: dict[str, str] = {}
        for pool in config.get("haproxy", {}).get("pools", []):
            pool_name = str(pool.get("name") or "")
            if not pool_name:
                continue
            pool_id = stable_id("service", hid, "haproxy-pool", pool_name)
            pool_ids[pool_name] = pool_id
            builder.node(
                pool_id,
                "service",
                pool_name,
                attributes={
                    "service_kind": "haproxy_pool",
                    "balance": pool.get("balance"),
                    "health_check": pool.get("health_check"),
                    "server_count": len(pool.get("servers", [])),
                },
                source="pfsense_config",
            )
            builder.edge("runs_on", pool_id, hid, source="pfsense_config")
            for server in pool.get("servers", []):
                address = _ip(server.get("address"))
                target_id = ips.get(address) if address else None
                if not target_id:
                    identity = address or str(server.get("name") or "")
                    if not identity:
                        continue
                    target_id = stable_id("external", "haproxy-endpoint", identity)
                    builder.node(
                        target_id,
                        "external",
                        str(server.get("name") or identity),
                        attributes={"address": address},
                        aliases=[address, server.get("name")],
                        source="pfsense_config",
                        confidence=0.9,
                    )
                builder.edge(
                    "depends_on",
                    pool_id,
                    target_id,
                    source="pfsense_config",
                    attributes={
                        "port": server.get("port"),
                        "configured_status": server.get("status"),
                        "runtime_health": "unknown",
                    },
                )

        for frontend in config.get("haproxy", {}).get("frontends", []):
            if str(frontend.get("status") or "active") != "active":
                continue
            frontend_name = str(frontend.get("name") or "")
            if not frontend_name:
                continue
            frontend_id = stable_id("service", hid, "haproxy-frontend", frontend_name)
            builder.node(
                frontend_id,
                "service",
                frontend_name,
                attributes={
                    "service_kind": "haproxy_frontend",
                    "mode": frontend.get("mode"),
                    "listeners": frontend.get("listeners", []),
                },
                source="pfsense_config",
            )
            builder.edge("runs_on", frontend_id, hid, source="pfsense_config")
            pool_id = pool_ids.get(str(frontend.get("default_pool") or ""))
            if pool_id:
                builder.edge(
                    "depends_on", frontend_id, pool_id, source="pfsense_config"
                )
            for listener in frontend.get("listeners", []):
                address = _ip(listener.get("address"))
                if address and address in vip_ids:
                    builder.edge(
                        "depends_on",
                        frontend_id,
                        vip_ids[address],
                        source="pfsense_config",
                        attributes={"port": listener.get("port")},
                    )

    if nvdct and isinstance(nvdct.get("objects"), Mapping):
        names, ips, macs = _identity_index(builder.nodes)
        objects = nvdct["objects"]
        owners: dict[str, str] = {}
        for object_id, obj in objects.items():
            if not isinstance(obj, Mapping):
                continue
            owner = _nvdct_owner(str(object_id), obj, names, ips, macs)
            if owner:
                if owner not in builder.nodes:
                    owner_name = str(obj.get("name") or owner.split(":", 1)[-1])
                    external = stable_id("external", "nvdct", str(object_id))
                    builder.node(
                        external,
                        "external",
                        owner_name,
                        attributes={"nvdct_object_id": object_id},
                        source="nvdct_lldp",
                        confidence=0.8,
                    )
                    owner = external
                owners[str(object_id)] = owner
            else:
                external = stable_id("external", object_id)
                builder.node(
                    external,
                    "external",
                    str(obj.get("name") or object_id),
                    attributes={"nvdct_object_id": object_id},
                    aliases=[object_id],
                    source="nvdct_lldp",
                    confidence=0.7,
                )
                owners[str(object_id)] = external
        for connection in nvdct.get("connections", []):
            parts = _nvdct_parts(connection)
            if not parts:
                continue
            left, right, metadata = parts
            left_id, right_id = _endpoint(left), _endpoint(right)
            if (
                not left_id
                or not right_id
                or left_id not in owners
                or right_id not in owners
            ):
                continue
            builder.edge(
                "connected_to",
                owners[left_id],
                owners[right_id],
                source="nvdct_lldp",
                directed=False,
                attributes={"metadata": metadata, "causal_evidence": False},
                confidence=0.95,
            )

    _canonicalize_asset_ids(builder)
    _finalize_host_statuses(builder)
    _connect_configured_networks(builder, parsed_networks)
    return builder.graph()
