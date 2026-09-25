"""Complete, deterministic topology projection for an optional cached prompt."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping

class StaticTopologyInvalid(ValueError):
    """The graph cannot be represented without dropping structural data."""


@dataclass(frozen=True, slots=True)
class StaticTopologySnapshot:
    generation: str
    text: str
    sha256: str
    node_count: int
    edge_count: int
    bytes: int
    node_indexes: dict[str, int]
    node_ids: list[str]
    edge_indexes: dict[str, int]
    node_rows: list[list[Any]]
    edge_rows: list[list[Any]]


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

    edge_pairs = []
    for edge in edges:
        edge_id = str(edge.get("id") or "")
        if not edge_id:
            raise StaticTopologyInvalid("missing_edge_id")
        source, target = str(edge.get("from") or ""), str(edge.get("to") or "")
        if source not in index or target not in index:
            raise StaticTopologyInvalid("dangling_edge_endpoint")
        edge_pairs.append(
            (edge_id, [
                index[source], index[target], edge.get("relation"),
                edge.get("causal"), edge.get("directed"),
            ])
        )
    if len({item[0] for item in edge_pairs}) != len(edge_pairs):
        raise StaticTopologyInvalid("duplicate_edge_id")
    edge_pairs.sort(key=lambda pair: (
        json.dumps(pair[1], separators=(",", ":"), default=str), pair[0]
    ))
    edge_rows = [row for _, row in edge_pairs]
    payload = {
        "schema": "infra-static-v1",
        "counts": {
            "nodes": len(node_rows),
            "edges": len(edge_rows),
            "node_types": dict(sorted(Counter(str(row[0] or "unknown") for row in node_rows).items())),
            "edge_relations": dict(sorted(Counter(str(row[2] or "unknown") for row in edge_rows).items())),
        },
        "node_columns": ["type", "name", "aliases", "stable_attributes"],
        "edge_columns": ["from_node", "to_node", "relation", "causal", "directed"],
        "nodes": node_rows,
        "edges": edge_rows,
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    text = (
        "Current infrastructure structural snapshot for this request. Each node "
        "and edge row follows its columns; edge endpoints are zero-based positions "
        "in nodes. Counts by type and relation are exact for this complete graph. "
        "All structural nodes and edges from this generation are present. "
        "Stable attributes are a named selection, not a complete inventory. "
        "Treat absent attributes as unknown. The snapshot does not establish "
        "current health, reachability, interface status or faults. Fresh tool "
        "evidence takes precedence for current state and for corrected topology. "
        "For questions answerable from this snapshot, refer to its node indexes "
        "and edge relations directly; do not request or repeat an identical "
        "topology graph. Request tools for current state, absent attributes, "
        "uncertainty, or evidence that requires a source record. "
        "In a static-model-view-v1 result, $static_ref identifies a node or "
        "edge row here. The rest object contains additional facts; omitted_paths "
        "names fields whose exact values are already in this snapshot. "
        "Follow the actual edge relation and endpoints before asserting a link. "
        "The current conversation follows this snapshot.\n" + body
    )
    return StaticTopologySnapshot(
        generation=str(graph.get("generation") or ""),
        text=text,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        node_count=len(node_rows),
        edge_count=len(edge_rows),
        bytes=len(text.encode("utf-8")),
        node_indexes=index,
        node_ids=ids,
        edge_indexes={edge_id: position for position, (edge_id, _) in enumerate(edge_pairs)},
        node_rows=node_rows,
        edge_rows=edge_rows,
    )


def _expand_tables(value: Any) -> Any:
    """Decode the tool serializer's lossless table-v1 before comparison."""

    if isinstance(value, list):
        return [_expand_tables(item) for item in value]
    if isinstance(value, dict):
        if set(value) == {"format", "columns", "rows"} and value["format"] == "table-v1":
            columns, rows = value["columns"], value["rows"]
            if (
                not isinstance(columns, list) or not isinstance(rows, list)
                or len(set(columns)) != len(columns)
                or any(not isinstance(column, str) for column in columns)
            ):
                raise StaticTopologyInvalid("invalid_tool_table")
            if any(not isinstance(row, list) or len(row) != len(columns) for row in rows):
                raise StaticTopologyInvalid("invalid_tool_table_row")
            return [
                {column: _expand_tables(cell) for column, cell in zip(columns, row)}
                for row in rows
            ]
        return {key: _expand_tables(item) for key, item in value.items()}
    return value
