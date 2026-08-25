from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def _escape(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def select_view(graph: Mapping[str, Any], view: str) -> dict[str, Any]:
    nodes = list(graph.get("nodes", []))
    edges = list(graph.get("edges", []))
    if view == "network":
        allowed = {"connected_to", "reachability_parent", "part_of"}
        edges = [edge for edge in edges if edge.get("relation") in allowed]
    elif view == "dependencies":
        edges = [edge for edge in edges if edge.get("causal")]
    elif view == "unaccounted":
        seeds = {
            node["id"]
            for node in nodes
            if node.get("attributes", {}).get("unaccounted")
        }
        edges = [
            edge
            for edge in edges
            if edge.get("from") in seeds or edge.get("to") in seeds
        ]
        seeds |= {edge["from"] for edge in edges} | {edge["to"] for edge in edges}
        nodes = [node for node in nodes if node.get("id") in seeds]
    used = {edge["from"] for edge in edges} | {edge["to"] for edge in edges}
    if view in {"network", "dependencies"}:
        nodes = [node for node in nodes if node.get("id") in used]
    return {**dict(graph), "nodes": nodes, "edges": edges, "view": view}


def write_json(graph: Mapping[str, Any], output: str | Path) -> Path:
    target = Path(output)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(graph, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)
    return target


def write_svg(graph: Mapping[str, Any], output: str | Path) -> Path:
    dot = shutil.which("dot")
    if not dot:
        raise RuntimeError("Graphviz 'dot' is not installed in the container")
    target = Path(output)
    dot_path = target.with_suffix(target.suffix + ".dot.tmp")
    colors = {
        "host": "#d6eaff",
        "service": "#d8f3dc",
        "interface": "#fff1c1",
        "external": "#eeeeee",
        "group": "#eadcf8",
    }
    lines = [
        "digraph topology {",
        '  graph [rankdir="LR", overlap="false", splines="true"];',
        '  node [shape="box", style="rounded,filled", fontname="Arial"];',
        '  edge [fontname="Arial", fontsize="9"];',
    ]
    for node in graph.get("nodes", []):
        color = colors.get(str(node.get("type")), "#ffffff")
        if node.get("attributes", {}).get("unaccounted"):
            color = "#ffd7d7"
        lines.append(
            f'  "{_escape(node["id"])}" [label="{_escape(node.get("name", node["id"]))}", fillcolor="{color}"];'
        )
    for edge in graph.get("edges", []):
        direction = "normal" if edge.get("directed") else "none"
        lines.append(
            f'  "{_escape(edge["from"])}" -> "{_escape(edge["to"])}" [dir="{direction}", label="{_escape(edge.get("relation"))}"];'
        )
    lines.append("}")
    dot_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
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
