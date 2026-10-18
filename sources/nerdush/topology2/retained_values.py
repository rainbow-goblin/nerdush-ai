"""Preserve graph value types across portable saved-result boundaries.

Only positions tagged by the executor are rehydrated. A user-created map with
the same keys as a serialized graph node remains an ordinary map.
"""
from __future__ import annotations

from .cypher_graph import Node
from .query_common import QueryError


def value_shape(value, budget, depth=0):
    """Describe graph-bearing paths, independent of row contents and domain."""
    budget.check()
    if depth > budget.limits.max_depth:
        raise QueryError("result_depth_limit")
    if isinstance(value, Node):
        return value_shape(value.value, budget, depth + 1) if value.projection else {"nodes": [value.kind]}
    if isinstance(value, dict):
        fields = {key: value_shape(item, budget, depth + 1) for key, item in value.items()}
        fields = {key: shape for key, shape in fields.items() if shape}
        return {"fields": fields} if fields else {}
    if isinstance(value, (list, tuple)):
        item_shape = {}
        for item in value:
            merge_shape(item_shape, value_shape(item, budget, depth + 1))
        return {"items": item_shape} if item_shape else {}
    return {}


def merge_shape(target, incoming):
    """Union descriptors without copying per-record values or graph identities."""
    if incoming.get("nodes"):
        target["nodes"] = sorted(set(target.get("nodes", ())) | set(incoming["nodes"]))
    for key, descriptor in incoming.get("fields", {}).items():
        merge_shape(target.setdefault("fields", {}).setdefault(key, {}), descriptor)
    if "items" in incoming:
        merge_shape(target.setdefault("items", {}), incoming["items"])
    return target


def bind_shape_types(kinds, name, shape, graph_kinds):
    """Keep declared graph field types even when a retained collection is empty."""
    from .query_schema import collection_type
    for field, descriptor in shape.get("fields", {}).items():
        spec = kinds.get(name, {}).get("fields", {}).get(field)
        if spec is None:
            continue
        collection = "items" in descriptor
        node_types = (descriptor["items"] if collection else descriptor).get("nodes", [])
        if len(node_types) == 1 and node_types[0] in graph_kinds:
            spec["type"] = f"list[{node_types[0]}]" if collection else node_types[0]
        elif descriptor.get("fields") or descriptor.get("items", {}).get("fields"):
            child = collection_type(spec["type"])
            bind_shape_types(kinds, child[1] if child else spec["type"],
                             descriptor.get("items", descriptor), graph_kinds)


def restore_graph_values(value, shape, view, origin, path=(), depth=0):
    """Restore declared graph nodes with their exact keys and source row lineage."""
    if not shape:
        return value
    view.budget.check()
    if depth > view.budget.limits.max_depth:
        raise QueryError("result_depth_limit")
    if isinstance(value, dict):
        kind = value.get("label")
        if (kind in shape.get("nodes", ()) and kind in view.schema.kinds
                and set(value) == {"label", "key", "properties"}
                and isinstance(value["properties"], dict)):
            return view.node(kind, value["properties"], ("retained", *origin, *path),
                             value["key"], path=".".join(map(str, path)), origin=origin)
        return {key: restore_graph_values(item, shape.get("fields", {}).get(key, {}),
                    view, origin, (*path, key), depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        return [restore_graph_values(item, shape.get("items", {}), view, origin,
                    (*path, index), depth + 1) for index, item in enumerate(value)]
    return value
