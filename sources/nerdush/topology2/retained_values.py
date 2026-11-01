"""Preserve graph value types across portable saved-result boundaries.

Only positions tagged by the executor are rehydrated. A user-created map with
the same keys as a serialized graph node remains an ordinary map.
"""
from __future__ import annotations

from .cypher_graph import GraphPath, Node
from .query_common import QueryError


def node_identity(value, view):
    """Retained observations keep their original identity, never a name rebind."""
    if value.external_identity is not None:
        return value.external_identity
    bundle = getattr(view.snapshot, "indexes", None)
    if bundle is None or bundle.entities is None:
        return None
    references = bundle.entities.tokens_for(value.value)
    if len(references) > 1 and value.address is not None:
        references = sorted({bundle.entities.by_address[address].token
            for address in bundle.entities.by_record.get(id(value.value), ())
            for _, owner in [bundle.scopes[address[0]].rows[address[1]]]
            if owner.host is value.host and bundle.context_addresses.get(id(owner)) == value.address})
    return (references[0], bundle.identity_generation) if len(references) == 1 else None


def validated_identity(kind, identity):
    """Check an original sidecar binding without consulting current topology."""
    if identity is None:
        return None
    from .identity import EntityReference
    try:
        exact = EntityReference.parse(identity[0])
    except (ValueError, TypeError) as exc:
        raise QueryError("invalid_retained_entity_reference") from exc
    if exact.kind != kind or not isinstance(identity[1], str) or not identity[1] or (
            exact.generation is not None and exact.generation != identity[1]):
        raise QueryError("invalid_retained_entity_reference")
    return identity


def value_references(value, view, path=(), depth=0, *, reference_sources=()):
    """Sidecar paths leave existing serialized Node shapes and UIDs unchanged."""
    view.budget.check()
    if depth > view.budget.limits.max_depth:
        raise QueryError("result_depth_limit")
    if isinstance(value, Node):
        if value.projection:
            yield from value_references(value.value, view, path, depth + 1, reference_sources=reference_sources)
            return
        if (identity := node_identity(value, view)) is not None:
            entry = {"path": list(path), "reference": identity[0], "generation": identity[1]}
            if value.kind == "Host":
                from .identity import host_identity_evidence
                evidence = {key: item for key, item in host_identity_evidence(value.value).items() if item}
                if evidence:
                    entry["locators"] = evidence
            yield entry
        # A selected parent also serializes its declared descendants. Capture
        # their identities now, even when the parent itself has no identity.
        # Paths retain map keys/list indexes as typed components, not dotted
        # strings, and never infer entities from untagged user-created maps.
        from .query_schema import collection_type
        for name, spec in view.schema.kinds.get(value.kind, {}).get("fields", {}).items():
            declared = spec["type"].removesuffix("?")
            collection = collection_type(declared)
            kind = collection[1] if collection else declared
            if kind not in view.schema.kinds or kind == "AssetSet":
                continue
            children = view.property(value, name)
            for child in children if collection and children is not None else [children]:
                if not isinstance(child, Node):
                    continue
                child_path = (*path, name, child.key) if collection else (*path, name)
                yield from value_references(child, view, child_path, depth + 1,
                                            reference_sources=reference_sources)
    elif isinstance(value, GraphPath):
        yield from value_references(value.nodes, view, (*path, "nodes"), depth + 1,
                                    reference_sources=reference_sources)
    elif isinstance(value, str) and value.startswith("entity:v1:"):
        # Scalar refs can occur inside collected maps/lists. Recognize only
        # exact source tokens: never reconstruct an identity from display data.
        generation, locators = None, {}
        for source in reference_sources:
            if value in source.get("entity_references", {}):
                generation = source["entity_references"][value]
                locators = source.get("entity_locators", {}).get(value, {})
        bundle = getattr(view.snapshot, "indexes", None)
        index = bundle.entities if bundle is not None else None
        addresses = index.references.get(value, ()) if index is not None else ()
        if generation is None and addresses:
            generation = bundle.identity_generation
            if len(addresses) == 1:
                address = next(iter(addresses))
                if index.by_address[address].kind == "Host":
                    from .identity import host_identity_evidence
                    record, _ = bundle.scopes[address[0]].rows[address[1]]
                    locators = {key: item for key, item in host_identity_evidence(record).items() if item}
        if generation is not None:
            from .identity import EntityReference
            try:
                exact = EntityReference.parse(value)
            except (ValueError, TypeError) as exc:
                raise QueryError("invalid_retained_entity_reference") from exc
            if not isinstance(generation, str) or not generation or (
                    exact.generation is not None and exact.generation != generation):
                raise QueryError("invalid_retained_entity_reference")
            yield {"path": list(path), "reference": value, "generation": generation,
                   **({"locators": locators} if locators else {})}
    elif isinstance(value, dict):
        for key, child in value.items():
            yield from value_references(child, view, (*path, str(key)), depth + 1,
                                        reference_sources=reference_sources)
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            yield from value_references(child, view, (*path, index), depth + 1,
                                        reference_sources=reference_sources)


def value_shape(value, budget, depth=0):
    """Describe graph-bearing paths, independent of row contents and domain."""
    budget.check()
    if depth > budget.limits.max_depth:
        raise QueryError("result_depth_limit")
    if isinstance(value, Node):
        return value_shape(value.value, budget, depth + 1) if value.projection else {"nodes": [value.kind]}
    if isinstance(value, GraphPath):
        return {"fields": {"nodes": value_shape(value.nodes, budget, depth + 1)}}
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


def restore_graph_values(value, shape, view, origin, path=(), depth=0, *, references=None):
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
            identity = validated_identity(kind, (references or {}).get(path))
            return view.node(kind, value["properties"], ("retained", *origin, *path),
                             value["key"], path=".".join(map(str, path)), origin=origin, external_identity=identity,
                             reference_path=path, reference_bindings=references)
        return {key: restore_graph_values(item, shape.get("fields", {}).get(key, {}),
                    view, origin, (*path, key), depth + 1, references=references) for key, item in value.items()}
    if isinstance(value, list):
        return [restore_graph_values(item, shape.get("items", {}), view, origin,
                    (*path, index), depth + 1, references=references) for index, item in enumerate(value)]
    return value
