"""Project configured overview fields from full retained records for display only."""

from nerdush.presentation.units import BYTE_FACTORS
from nerdush.topology2.query_schema import collection_type


def validate_record_overviews(settings, schema):
    """Reject drift from the canonical schema before accepting configuration."""
    for kind, fields in settings.record_overviews.items():
        if kind not in schema.kinds or not fields:
            raise ValueError("Invalid record overview: " + kind)
        paths = set()
        for field in fields:
            declared = schema.path_type(kind, field.path.split("."))
            if field.path in paths or not field.labels.get("en"):
                raise ValueError("Duplicate or unlabeled record overview: " + kind + "." + field.path)
            paths.add(field.path)
            collection = collection_type(declared.removesuffix("?"))
            if field.operation == "count":
                if not collection or field.unit or field.display_unit:
                    raise ValueError("Overview count requires a collection without units")
            elif declared.removesuffix("?") in schema.kinds or collection and collection[1] in schema.kinds:
                raise ValueError("Overview value requires scalar fields or scalar collections")
            if field.display_unit and (field.unit != "bytes" or field.display_unit not in BYTE_FACTORS):
                raise ValueError("Invalid record overview display unit")
            if field.unit:
                owner = kind
                for part in field.path.split("."):
                    spec = schema.kinds[owner]["fields"][part]
                    owner = spec["type"].removesuffix("?")
                if spec.get("unit") != "byte":
                    raise ValueError("Byte overview requires a schema-declared byte field")


def _properties(value):
    """Unwrap only typed Cypher node envelopes, not arbitrary source maps."""
    return value["properties"] if isinstance(value, dict) and isinstance(value.get("label"), str) and isinstance(value.get("properties"), dict) else value


def _read(value, path):
    for part in path.split("."):
        if part == "key" and isinstance(value, dict) and isinstance(value.get("label"), str) and isinstance(value.get("properties"), dict):
            value = value["properties"].get("key", value.get("key"))
            continue
        value = _properties(value)
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _record(value, kind):
    """Resolve canonical and saved-result wrappers backed by typed query metadata."""
    while isinstance(value, dict) and isinstance(value.get("label"), str) and isinstance(value.get("properties"), dict):
        if value["label"] == kind:
            return value
        value = value["properties"]
    return None


def overview_projection(rows, columns, settings, language, column_type, column_semantics):
    """Keep every selected row; narrow only explicitly configured record columns."""
    projected = [dict(row) for row in rows]
    selected, expanded = [], False
    for column in columns:
        values = [row.get(column.key) for row in rows if row.get(column.key) is not None]
        kind = column_semantics.get(column.key, {}).get("record_kind")
        fields = settings.record_overviews.get(kind, [])
        if not fields or any(_record(value, kind) is None for value in values):
            selected.append(column)
            continue
        used = {key for row in projected for key in row} | {item.key for item in selected}
        keys = []
        for field in fields:
            key = column.key + "." + field.path
            while key in used:
                key = "$overview." + key
            used.add(key)
            keys.append(key)
        expanded = True
        for field, key in zip(fields, keys, strict=True):
            selected.append(column_type(key=key, label=field.labels.get(language, field.labels["en"]),
                                        unit=field.unit, display_unit=field.display_unit))
            for source, target in zip(rows, projected, strict=True):
                value = _read(_record(source.get(column.key), kind), field.path)
                target[key] = (len(value) if isinstance(value, (dict, list, tuple)) else None) if field.operation == "count" else value
    return projected, selected, expanded
