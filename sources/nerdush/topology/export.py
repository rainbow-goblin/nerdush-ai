from __future__ import annotations

import ipaddress
import json
import os
import shutil
import subprocess
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any


# Produce escape for versioned topology queries.
def _escape(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


# Produce items for versioned topology queries.
def _items(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


# Produce attrs for versioned topology queries.
def _attrs(value: Mapping[str, Any]) -> Mapping[str, Any]:
    attributes = value.get("attributes")
    return attributes if isinstance(attributes, Mapping) else {}


# Produce owner map for versioned topology queries.
def _owner_map(edges: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    return {
        str(edge.get("from")): str(edge.get("to"))
        for edge in edges
        if edge.get("relation") in {"part_of", "runs_on"}
    }


# Produce visual node for versioned topology queries.
def _visual_node(
    node: Mapping[str, Any], *, group: str | None = None, root: bool = False
) -> dict[str, Any]:
    attributes = _attrs(node)
    selected = {
        key: attributes[key]
        for key in (
            "address",
            "criticality",
            "unaccounted",
            "owner",
            "name",
            "mac",
            "admin_status",
            "oper_status",
            "active",
            "discovery_network",
            "lldp_chassis_id",
            "nvdct_object_id",
        )
        if key in attributes
    }
    if group:
        selected["visual_group"] = group
    if root:
        selected["visual_root"] = True
    return {
        "id": node.get("id"),
        "type": node.get("type"),
        "name": node.get("name") or node.get("id"),
        "aliases": _items(node.get("aliases")),
        "attributes": selected,
        "sources": _items(node.get("sources")),
    }


# Produce network group for versioned topology queries.
def _network_group(
    node: Mapping[str, Any], networks: Iterable[Mapping[str, Any]]
) -> str:
    attributes = _attrs(node)
    explicit = str(attributes.get("discovery_network") or "").strip()
    if explicit:
        return explicit
    try:
        address = ipaddress.ip_address(str(attributes.get("address")))
    except ValueError:
        return "Other"
    for item in networks:
        try:
            network = ipaddress.ip_network(str(item.get("cidr")), strict=False)
        except ValueError:
            continue
        if address in network:
            return str(item.get("name") or item.get("id") or network)
    return "Other"


# Produce projected for versioned topology queries.
def _projected(
    graph: Mapping[str, Any],
    *,
    nodes: Iterable[Mapping[str, Any]],
    edges: Iterable[Mapping[str, Any]],
    view: str,
    **extra: Any,
) -> dict[str, Any]:
    selected_nodes = list(nodes)
    selected_edges = list(edges)
    result = dict(graph)
    result["canonical_summary"] = graph.get("canonical_summary") or graph.get(
        "summary", {}
    )
    result["summary"] = {
        "nodes": len(selected_nodes),
        "edges": len(selected_edges),
        "hosts": sum(node.get("type") == "host" for node in selected_nodes),
        "interfaces": sum(
            node.get("type") == "interface" for node in selected_nodes
        ),
        "services": sum(node.get("type") == "service" for node in selected_nodes),
        "external": sum(node.get("type") == "external" for node in selected_nodes),
    }
    result["nodes"] = selected_nodes
    result["edges"] = selected_edges
    result["view"] = view
    result.update(extra)
    return result


# Produce overview edges for versioned topology queries.
def _overview_edges(
    graph: Mapping[str, Any], *, include_external: bool
) -> list[dict[str, Any]]:
    nodes = {str(node.get("id")): node for node in graph.get("nodes", [])}
    owners = _owner_map(graph.get("edges", []))
    aggregated: dict[tuple[str, str, str, bool], dict[str, Any]] = {}
    for edge in graph.get("edges", []):
        relation = str(edge.get("relation") or "")
        if relation not in {"connected_to", "reachability_parent"}:
            continue
        source = owners.get(str(edge.get("from")), str(edge.get("from")))
        target = owners.get(str(edge.get("to")), str(edge.get("to")))
        if source == target or source not in nodes or target not in nodes:
            continue
        types = {nodes[source].get("type"), nodes[target].get("type")}
        if not types <= {"host", "external"}:
            continue
        if not include_external and "external" in types:
            continue
        directed = bool(edge.get("directed")) and relation != "connected_to"
        if not directed and source > target:
            source, target = target, source
        key = (relation, source, target, directed)
        item = aggregated.setdefault(
            key,
            {
                "id": f"visual:{relation}:{source}:{target}",
                "relation": relation,
                "from": source,
                "to": target,
                "directed": directed,
                "causal": False,
                "attributes": {"links_count": 0, "source_edge_ids": []},
                "sources": [],
            },
        )
        item["attributes"]["links_count"] += 1
        if edge.get("id"):
            item["attributes"]["source_edge_ids"].append(str(edge["id"]))
        item["sources"] = sorted(
            set(_items(item.get("sources"))) | set(_items(edge.get("sources")))
        )
    return sorted(
        aggregated.values(),
        key=lambda edge: (
            str(edge.get("relation")),
            str(edge.get("from")),
            str(edge.get("to")),
        ),
    )


def project_overview(
    graph: Mapping[str, Any],
    *,
    include_external: bool = False,
    include_isolated: bool = False,
    network_groups: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Collapse interfaces into owners and aggregate parallel physical links."""

    all_nodes = list(graph.get("nodes", []))
    edges = _overview_edges(graph, include_external=include_external)
    used = {str(edge["from"]) for edge in edges} | {
        str(edge["to"]) for edge in edges
    }
    if include_isolated:
        used |= {
            str(node.get("id"))
            for node in all_nodes
            if node.get("type") == "host"
        }
    allowed = {"host", "external"} if include_external else {"host"}
    nodes = [
        _visual_node(
            node,
            group=(
                "External"
                if node.get("type") == "external"
                else _network_group(node, network_groups)
            ),
        )
        for node in all_nodes
        if str(node.get("id")) in used and node.get("type") in allowed
    ]
    return _projected(
        graph,
        nodes=nodes,
        edges=edges,
        view="overview",
        projection={
            "interfaces_collapsed": True,
            "external_included": include_external,
            "isolated_included": include_isolated,
        },
    )


def project_l2(
    graph: Mapping[str, Any], *, include_external: bool = True
) -> dict[str, Any]:
    """Keep LLDP links, participating interfaces and their owner hosts only."""

    all_nodes = list(graph.get("nodes", []))
    all_edges = list(graph.get("edges", []))
    by_id = {str(node.get("id")): node for node in all_nodes}
    owners = _owner_map(all_edges)
    connected: list[dict[str, Any]] = []
    used: set[str] = set()
    for raw in all_edges:
        if raw.get("relation") != "connected_to":
            continue
        source, target = str(raw.get("from")), str(raw.get("to"))
        if source not in by_id or target not in by_id:
            continue
        if not include_external and (
            by_id[source].get("type") == "external"
            or by_id[target].get("type") == "external"
        ):
            continue
        edge = dict(raw)
        edge["attributes"] = {
            key: value
            for key, value in _attrs(raw).items()
            if key
            in {
                "local_interface",
                "remote_port",
                "remote_port_description",
                "causal_evidence",
            }
        }
        connected.append(edge)
        used.update((source, target))
        if source in owners:
            used.add(owners[source])
        if target in owners:
            used.add(owners[target])
    part_of = [
        dict(edge)
        for edge in all_edges
        if edge.get("relation") == "part_of"
        and str(edge.get("from")) in used
        and str(edge.get("to")) in used
    ]
    nodes = [
        _visual_node(node)
        for node in all_nodes
        if str(node.get("id")) in used
    ]
    return _projected(
        graph,
        nodes=nodes,
        edges=[*part_of, *connected],
        view="l2",
        projection={
            "participating_interfaces_only": True,
            "external_included": include_external,
        },
    )


def project_host_detail(
    graph: Mapping[str, Any],
    root_id: str,
    *,
    depth: int = 1,
    include_external: bool = True,
    network_groups: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build a bounded port-aware neighborhood around one host."""

    all_nodes = list(graph.get("nodes", []))
    all_edges = list(graph.get("edges", []))
    by_id = {str(node.get("id")): node for node in all_nodes}
    owners = _owner_map(all_edges)
    root = owners.get(root_id, root_id)
    overview = project_overview(
        graph,
        include_external=include_external,
        network_groups=network_groups,
    )
    adjacency: dict[str, set[str]] = defaultdict(set)
    for edge in overview.get("edges", []):
        source, target = str(edge.get("from")), str(edge.get("to"))
        adjacency[source].add(target)
        adjacency[target].add(source)
    assets = {root}
    queue: deque[tuple[str, int]] = deque([(root, 0)])
    bounded_depth = max(1, min(int(depth), 3))
    while queue:
        current, level = queue.popleft()
        if level >= bounded_depth:
            continue
        for neighbor in sorted(adjacency.get(current, set())):
            if neighbor not in assets:
                assets.add(neighbor)
                queue.append((neighbor, level + 1))

    used = set(assets)
    selected_edges: list[dict[str, Any]] = []
    interfaces: set[str] = set()
    for edge in all_edges:
        relation = str(edge.get("relation") or "")
        if relation not in {"connected_to", "reachability_parent"}:
            continue
        source, target = str(edge.get("from")), str(edge.get("to"))
        projected_source = owners.get(source, source)
        projected_target = owners.get(target, target)
        if projected_source not in assets or projected_target not in assets:
            continue
        item = dict(edge)
        if relation == "connected_to":
            item["attributes"] = {
                key: value
                for key, value in _attrs(edge).items()
                if key
                in {
                    "local_interface",
                    "remote_port",
                    "remote_port_description",
                    "causal_evidence",
                }
            }
        selected_edges.append(item)
        used.update((source, target, projected_source, projected_target))
        if by_id.get(source, {}).get("type") == "interface":
            interfaces.add(source)
        if by_id.get(target, {}).get("type") == "interface":
            interfaces.add(target)
    selected_edges.extend(
        dict(edge)
        for edge in all_edges
        if edge.get("relation") == "part_of"
        and str(edge.get("from")) in interfaces
        and str(edge.get("to")) in used
    )
    nodes = [
        _visual_node(node, root=str(node.get("id")) == root)
        for node in all_nodes
        if str(node.get("id")) in used
    ]
    return _projected(
        graph,
        nodes=nodes,
        edges=selected_edges,
        view="host-detail",
        root=root,
        depth=bounded_depth,
        projection={
            "participating_interfaces_only": True,
            "external_included": include_external,
        },
    )


# Select view.
def select_view(
    graph: Mapping[str, Any],
    view: str,
    *,
    include_external: bool = False,
    include_isolated: bool = False,
    network_groups: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    if view == "overview":
        return project_overview(
            graph,
            include_external=include_external,
            include_isolated=include_isolated,
            network_groups=network_groups,
        )
    if view in {"l2", "network"}:
        return project_l2(graph, include_external=include_external)

    nodes = list(graph.get("nodes", []))
    edges = list(graph.get("edges", []))
    if view == "dependencies":
        edges = [edge for edge in edges if edge.get("causal")]
    elif view == "unaccounted":
        seeds = {
            str(node["id"])
            for node in nodes
            if _attrs(node).get("unaccounted")
        }
        edges = [
            edge
            for edge in edges
            if edge.get("from") in seeds or edge.get("to") in seeds
        ]
        seeds |= {str(edge["from"]) for edge in edges} | {
            str(edge["to"]) for edge in edges
        }
        nodes = [node for node in nodes if str(node.get("id")) in seeds]
    if view == "dependencies":
        used = {str(edge["from"]) for edge in edges} | {
            str(edge["to"]) for edge in edges
        }
        nodes = [node for node in nodes if str(node.get("id")) in used]
    return _projected(graph, nodes=nodes, edges=edges, view=view)

# Write json.
def write_json(graph: Mapping[str, Any], output: str | Path) -> Path:
    target = Path(output)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(graph, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)
    return target


# Produce dot attributes for versioned topology queries.
def _dot_attributes(values: Mapping[str, Any]) -> str:
    return ", ".join(
        f'{key}="{_escape(value)}"'
        for key, value in values.items()
        if value is not None and value != ""
    )


# Produce edge color for versioned topology queries.
def _edge_color(edge: Mapping[str, Any]) -> str:
    sources = set(map(str, _items(edge.get("sources"))))
    if len(sources) > 1:
        return "#5f6368"
    if "openssh_netconf" in sources:
        return "#238b45"
    if "nvdct_lldp" in sources:
        return "#2b6cb0"
    if "checkmk_livestatus" in sources:
        return "#7b61a8"
    return "#8a9099"


def render_dot(graph: Mapping[str, Any]) -> str:
    """Render a compact DOT document; Graphviz conversion stays separate."""

    colors = {
        "host": "#d6eaff",
        "service": "#d8f3dc",
        "interface": "#fff1c1",
        "external": "#eeeeee",
        "group": "#eadcf8",
    }
    summary = graph.get("summary")
    summary = summary if isinstance(summary, Mapping) else {}
    title = (
        f"Nerdush topology — {graph.get('view', 'all')}"
        f"  |  {summary.get('nodes', 0)} nodes / {summary.get('edges', 0)} edges"
    )
    lines = [
        "digraph topology {",
        "  graph ["
        + _dot_attributes(
            {
                "rankdir": "LR",
                "overlap": "false",
                "splines": "spline",
                "outputorder": "edgesfirst",
                "bgcolor": "#ffffff",
                "pad": "0.2",
                "nodesep": "0.24",
                "ranksep": "0.65",
                "fontname": "Arial",
                "fontsize": "12",
                "labelloc": "t",
                "label": title,
                "newrank": "true",
            }
        )
        + "];",
        (
            '  node [shape="box", style="rounded,filled", fontname="Arial", '
            'fontsize="10", margin="0.08,0.05", color="#7f8c9a"];'
        ),
        (
            '  edge [fontname="Arial", fontsize="8", arrowsize="0.65", '
            'color="#8a9099"];'
        ),
    ]
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    ungrouped: list[Mapping[str, Any]] = []
    for node in graph.get("nodes", []):
        group = str(_attrs(node).get("visual_group") or "").strip()
        if graph.get("view") == "overview" and group:
            grouped[group].append(node)
        else:
            ungrouped.append(node)

    # Produce append node for versioned topology queries.
    def append_node(node: Mapping[str, Any], indent: str = "  ") -> None:
        attributes = _attrs(node)
        fill = colors.get(str(node.get("type")), "#ffffff")
        border, penwidth = "#7f8c9a", "1"
        if attributes.get("unaccounted"):
            fill, border = "#ffd7d7", "#c0392b"
        if attributes.get("visual_root"):
            border, penwidth = "#1a73e8", "3"
        shape = {
            "external": "ellipse",
            "interface": "box",
            "service": "component",
        }.get(str(node.get("type")), "box")
        name = node.get("name") or node.get("id")
        tooltip = [str(name)]
        if attributes.get("address"):
            tooltip.append(str(attributes["address"]))
        if attributes.get("visual_group"):
            tooltip.append(str(attributes["visual_group"]))
        if node.get("sources"):
            tooltip.append("sources: " + ", ".join(map(str, node["sources"])))
        values = {
            "label": name,
            "fillcolor": fill,
            "color": border,
            "penwidth": penwidth,
            "shape": shape,
            "tooltip": " | ".join(tooltip),
        }
        if node.get("type") == "interface":
            values.update({"fontsize": "8", "margin": "0.04,0.03"})
        lines.append(
            f'{indent}"{_escape(node["id"])}" [{_dot_attributes(values)}];'
        )

    for index, (group, members) in enumerate(sorted(grouped.items())):
        lines.extend(
            [
                f"  subgraph cluster_{index} {{",
                "    graph ["
                + _dot_attributes(
                    {
                        "label": group,
                        "color": "#d7dde5",
                        "style": "rounded",
                        "fontname": "Arial",
                        "fontsize": "11",
                    }
                )
                + "];",
            ]
        )
        for node in sorted(members, key=lambda item: str(item.get("name"))):
            append_node(node, "    ")
        lines.append("  }")
    for node in sorted(ungrouped, key=lambda item: str(item.get("name"))):
        append_node(node)

    for edge in graph.get("edges", []):
        relation = str(edge.get("relation") or "")
        direction = "normal" if edge.get("directed") else "none"
        count = int(_attrs(edge).get("links_count") or 1)
        label, style = "", "solid"
        if relation == "connected_to":
            label = f"×{count}" if count > 1 else ""
        elif relation == "reachability_parent":
            label, style = "parent", "dashed"
        elif relation == "part_of":
            direction, style = "none", "dotted"
        elif graph.get("view") not in {"overview", "l2", "host-detail"}:
            label = relation
        sources = ", ".join(map(str, _items(edge.get("sources"))))
        tooltip = relation
        if count > 1:
            tooltip += f" ({count} collapsed links)"
        if sources:
            tooltip += f" | sources: {sources}"
        values = {
            "dir": direction,
            "label": label,
            "style": style,
            "color": _edge_color(edge),
            "penwidth": "1.8" if relation == "connected_to" else "1.2",
            "tooltip": tooltip,
        }
        lines.append(
            f'  "{_escape(edge["from"])}" -> "{_escape(edge["to"])}" '
            f'[{_dot_attributes(values)}];'
        )
    lines.append("}")
    return "\n".join(lines) + "\n"


# Write svg.
def write_svg(graph: Mapping[str, Any], output: str | Path) -> Path:
    dot = shutil.which("dot")
    if not dot:
        raise RuntimeError("Graphviz 'dot' is not installed in the container")
    target = Path(output)
    dot_path = target.with_suffix(target.suffix + ".dot.tmp")
    dot_path.write_text(render_dot(graph), encoding="utf-8")
    try:
        result = subprocess.run(
            [dot, "-Tsvg", str(dot_path), "-o", str(target)],
            check=False,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "Graphviz render failed: " + result.stderr.strip()[-2000:]
            )
        os.chmod(target, 0o600)
        return target
    finally:
        dot_path.unlink(missing_ok=True)
