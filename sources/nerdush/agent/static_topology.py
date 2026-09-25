"""Complete, deterministic topology projection for an optional cached prompt."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping


class StaticTopologyInvalid(ValueError):
    """The graph cannot be represented without dropping structural data."""


@dataclass(frozen=True, slots=True)
class StaticTopologySnapshot:
    text: str
    sha256: str
    node_count: int
    edge_count: int
    bytes: int


def build_static_topology(graph: Mapping[str, Any]) -> StaticTopologySnapshot:
    """Preserve every node and edge; strip only observations and provenance.

    The rows contain positions, so ordering is deterministic across equivalent
    Redis generations. No size limit or slicing is applied here: callers must
    reject the *entire* snapshot if it exceeds their configured token budget.
    """

    nodes = graph.get("nodes")
    edges = graph.get("edges")
    if not isinstance(nodes, list) or not isinstance(edges, list) or not nodes:
        raise StaticTopologyInvalid("missing_nodes_or_edges")
    if any(not isinstance(node, dict) for node in nodes) or any(
        not isinstance(edge, dict) for edge in edges
    ):
        raise StaticTopologyInvalid("invalid_node_or_edge")

    ordered_nodes = sorted(nodes, key=lambda n: str(n.get("id", "")))
    ids = [str(node.get("id") or "") for node in ordered_nodes]
    if "" in ids or len(ids) != len(set(ids)):
        raise StaticTopologyInvalid("missing_or_duplicate_node_id")
    index = {node_id: position for position, node_id in enumerate(ids)}

    node_rows = []
    for node in ordered_nodes:
        aliases = node.get("aliases") or []
        if not isinstance(aliases, list):
            raise StaticTopologyInvalid("invalid_aliases")
        attributes = node.get("attributes") or {}
        if not isinstance(attributes, dict):
            raise StaticTopologyInvalid("invalid_attributes")
        kind = str(node.get("type") or "")
        stable: dict[str, Any] = {}
        stable_fields = {
            "host": ("address", "addresses", "macs", "canonical_name"),
            "interface": ("mac", "ipv4", "ipv4_addresses", "addresses", "physical"),
            "network": ("cidr", "network_id", "dns_servers"),
            "service": ("service_kind", "protocol", "port", "address", "listeners"),
            "external": ("address", "nvdct_object_id", "lldp_chassis_id"),
            "logical_object": ("address", "canonical_name"),
        }
        for field in stable_fields.get(kind, ()):
            if field in attributes:
                stable[field] = attributes[field]
        # Stable identity facts are small; hardware lists, host keys, probes,
        # availability and interface oper status do not belong in this prefix.
        if kind == "host":
            identity = attributes.get("identity")
            if isinstance(identity, dict) and "verified_ips" in identity:
                stable["verified_ips"] = identity["verified_ips"]
            facts = attributes.get("facts")
            if isinstance(facts, dict):
                selected = {
                    key: facts[key]
                    for key in ("model", "system", "virtualization_type")
                    if key in facts
                }
                if selected:
                    stable["facts"] = selected
        node_rows.append([kind, node.get("name"), aliases, stable])

    edge_rows = []
    for edge in edges:
        source, target = str(edge.get("from") or ""), str(edge.get("to") or "")
        if source not in index or target not in index:
            raise StaticTopologyInvalid("dangling_edge_endpoint")
        edge_rows.append(
            [
                index[source], index[target], edge.get("relation"),
                edge.get("causal"), edge.get("directed"),
            ]
        )
    edge_rows.sort(key=lambda row: json.dumps(row, separators=(",", ":"), default=str))
    payload = {
        "schema": "infra-static-v1",
        "node_columns": ["type", "name", "aliases", "stable_attributes"],
        "edge_columns": ["from_node", "to_node", "relation", "causal", "directed"],
        "nodes": node_rows,
        "edges": edge_rows,
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    text = (
        "Infrastructure structural snapshot for this conversation. Each node "
        "and edge row follows its columns; edge endpoints are zero-based positions "
        "in nodes. All structural nodes and edges from this generation are present. "
        "Stable attributes are a named selection, not a complete inventory. "
        "Treat absent attributes as unknown. The snapshot does not establish "
        "current health, reachability, interface status or faults. Fresh tool "
        "evidence takes precedence for current state and for corrected topology. "
        "Follow the actual edge relation and endpoints before asserting a link. "
        "The current conversation follows this snapshot.\n" + body
    )
    return StaticTopologySnapshot(
        text=text,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        node_count=len(node_rows),
        edge_count=len(edge_rows),
        bytes=len(text.encode("utf-8")),
    )
