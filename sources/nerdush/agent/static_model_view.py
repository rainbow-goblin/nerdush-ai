"""Reversible references to static topology in any model-visible JSON result."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from nerdush.data_integrity import load_json_without_duplicate_keys

from .static_topology import StaticTopologyInvalid, StaticTopologySnapshot


@dataclass(frozen=True, slots=True)
class StaticModelView:
    text: str
    node_refs: int
    edge_refs: int
    field_refs: int


# Check same for the agent's evidence workflow.
def _same(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same(left[key], right[key]) for key in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _same(a, b) for a, b in zip(left, right)
        )
    return left == right


# Produce value at for the agent's evidence workflow.
def _value_at(root: dict[str, Any], path: tuple[str, ...]) -> tuple[bool, Any]:
    value: Any = root
    for part in path:
        if not isinstance(value, dict) or part not in value:
            return False, None
        value = value[part]
    return True, value


# Remove at.
def _remove_at(root: dict[str, Any], path: tuple[str, ...]) -> None:
    value = root
    for part in path[:-1]:
        value = value[part]
    del value[path[-1]]


# Produce static paths for the agent's evidence workflow.
def _static_paths(stable: dict[str, Any]) -> list[tuple[tuple[str, ...], Any]]:
    fields: list[tuple[tuple[str, ...], Any]] = []
    for key, value in stable.items():
        if key == "facts":
            if isinstance(value, dict):
                fields.extend(
                    (("attributes", "facts", name), fact)
                    for name, fact in value.items()
                )
        elif key == "verified_ips":
            fields.append((("attributes", "identity", key), value))
        else:
            fields.append((("attributes", key), value))
    return fields


# Check whether the value has reserved.
def _has_reserved(value: Any) -> bool:
    if isinstance(value, dict):
        return ("$static_ref" in value or "$static_table" in value
                or any(_has_reserved(v) for v in value.values()))
    if isinstance(value, list):
        return any(_has_reserved(v) for v in value)
    return False


# Encode the requested value.
def _encode(value: Any, snapshot: StaticTopologySnapshot, counts: dict[str, int]) -> Any:
    if isinstance(value, list):
        return [_encode(item, snapshot, counts) for item in value]
    if not isinstance(value, dict):
        return value
    if "generation" in value and value["generation"] != snapshot.generation:
        # Do not refer to another generation, even if its names happen to match.
        return value

    if set(value) == {"format", "columns", "rows"} and value["format"] == "table-v1":
        columns, rows = value["columns"], value["rows"]
        if (not isinstance(columns, list) or not isinstance(rows, list)
                or any(not isinstance(column, str) for column in columns)
                or len(set(columns)) != len(columns)
                or any(not isinstance(row, list) or len(row) != len(columns) for row in rows)):
            raise StaticTopologyInvalid("invalid_tool_table")
        before = counts["node"] + counts["edge"]
        encoded_rows = [
            _encode(dict(zip(columns, row)), snapshot, counts) for row in rows
        ]
        if counts["node"] + counts["edge"] > before:
            return {"$static_table": {"columns": columns, "rows": encoded_rows}}
        return value

    node_id = value.get("id")
    position = snapshot.node_indexes.get(node_id) if isinstance(node_id, str) else None
    if position is not None and {"type", "name", "aliases"}.issubset(value):
        kind, name, aliases, stable = snapshot.node_rows[position]
        if (
            _same(value["type"], kind)
            and _same(value["name"], name)
            and _same(value["aliases"], aliases)
        ):
            rest = {
                key: item for key, item in value.items()
                if key not in {"type", "name", "aliases"}
            }
            rest = json.loads(json.dumps(rest, ensure_ascii=False))
            omitted: list[list[str]] = []
            for path, expected in _static_paths(stable):
                present, actual = _value_at(rest, path)
                if present and _same(actual, expected):
                    _remove_at(rest, path)
                    omitted.append(list(path))
            counts["node"] += 1
            counts["field"] += len(omitted) + 3
            return {
                "$static_ref": ["node", position],
                "rest": _encode(rest, snapshot, counts),
                "omitted_paths": omitted,
            }

    edge_position = (
        snapshot.edge_indexes.get(node_id) if isinstance(node_id, str) else None
    )
    fields = ("from", "to", "relation", "causal", "directed")
    if edge_position is not None and set(fields).issubset(value):
        source, target, relation, causal, directed = snapshot.edge_rows[edge_position]
        if (
            _same(value["from"], snapshot.node_ids[source])
            and _same(value["to"], snapshot.node_ids[target])
            and all(
                _same(value[key], expected)
                for key, expected in zip(fields[2:], (relation, causal, directed))
            )
        ):
            counts["edge"] += 1
            counts["field"] += len(fields)
            return {
                "$static_ref": ["edge", edge_position],
                "rest": _encode(
                    {key: item for key, item in value.items() if key not in fields},
                    snapshot, counts,
                ),
            }
    return {key: _encode(item, snapshot, counts) for key, item in value.items()}


# Produce restore for the agent's evidence workflow.
def _restore(value: Any, snapshot: StaticTopologySnapshot) -> Any:
    if isinstance(value, list):
        return [_restore(item, snapshot) for item in value]
    if not isinstance(value, dict):
        return value
    if "$static_table" in value:
        table = value["$static_table"]
        columns = table["columns"]
        rows = [_restore(item, snapshot) for item in table["rows"]]
        return {
            "format": "table-v1", "columns": columns,
            "rows": [[item[column] for column in columns] for item in rows],
        }
    if "$static_ref" not in value:
        return {key: _restore(item, snapshot) for key, item in value.items()}
    kind, position = value["$static_ref"]
    rest = _restore(value["rest"], snapshot)
    if not isinstance(rest, dict):
        raise StaticTopologyInvalid("invalid_reference_rest")
    if kind == "node":
        node_type, name, aliases, stable = snapshot.node_rows[position]
        result = {**rest, "type": node_type, "name": name, "aliases": aliases}
        for path in value["omitted_paths"]:
            expected = dict(_static_paths(stable)).get(tuple(path))
            current = result
            for part in path[:-1]:
                current = current[part]
            current[path[-1]] = expected
        return result
    if kind == "edge":
        source, target, relation, causal, directed = snapshot.edge_rows[position]
        return {
            **rest,
            "from": snapshot.node_ids[source],
            "to": snapshot.node_ids[target],
            "relation": relation,
            "causal": causal,
            "directed": directed,
        }
    raise StaticTopologyInvalid("unknown_reference_kind")


def restore_static_model_view(
    text: str, snapshot: StaticTopologySnapshot
) -> Any:
    """Restore a model view for integrity checks or independent inspection."""

    envelope = load_json_without_duplicate_keys(text)
    if (
        not isinstance(envelope, dict)
        or envelope.get("format") != "static-model-view-v1"
        or envelope.get("static_snapshot_sha256") != snapshot.sha256
    ):
        raise StaticTopologyInvalid("invalid_model_view")
    return _restore(envelope["data"], snapshot)


def project_static_model_view(
    payload: str,
    snapshot: StaticTopologySnapshot,
    *,
    evidence_ref: str = "",
) -> StaticModelView | None:
    """Only return a shorter view proven to reconstruct every original value."""

    try:
        original = load_json_without_duplicate_keys(payload)
        if _has_reserved(original):
            return None
        counts = {"node": 0, "edge": 0, "field": 0}
        projected = _encode(original, snapshot, counts)
        if not counts["node"] and not counts["edge"]:
            return None
        envelope = {
            "format": "static-model-view-v1",
            "static_snapshot_sha256": snapshot.sha256,
            "source_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            "evidence_ref": evidence_ref,
            "data": projected,
        }
        text = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        if len(text) >= len(payload):
            return None
        if not _same(restore_static_model_view(text, snapshot), original):
            raise StaticTopologyInvalid("model_view_roundtrip_failed")
        return StaticModelView(text, counts["node"], counts["edge"], counts["field"])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
