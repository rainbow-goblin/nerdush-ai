"""Describe direct topology paths from the authoritative static declaration."""
from __future__ import annotations

import re
from copy import deepcopy

from .query_language import QueryError


def collection_type(declared: str) -> tuple[str, str] | None:
    """Identify collection element types without executing declaration text."""
    if declared == "AssetSet":
        return "list", "str"
    match = re.fullmatch(r"(list|map)\[(?:str -> )?([A-Za-z_0-9]+)\]", declared)
    return (match[1], match[2]) if match else None


class QuerySchema:
    """Keep static paths distinct from socket-backed Live observations."""

    def __init__(self, catalogue):
        """Copy static declarations without adding virtual monitoring aliases."""
        self.kinds = deepcopy(catalogue.declaration.kinds)
        self.roots = self.kinds["Snapshot"]["fields"]

    def root_kind(self, path: list[str]) -> str:
        """Validate a collection traversal and return its record type."""
        kind = "Snapshot"
        for name in path:
            spec = self.kinds.get(kind, {}).get("fields", {}).get(name)
            if spec is None:
                raise QueryError(f"unknown_static_field: {kind}.{name}")
            declared = spec["type"].removesuffix("?")
            collection = collection_type(declared)
            kind = collection[1] if collection else declared
        if kind not in self.kinds:
            raise QueryError("GET_requires_record_collection")
        return kind

    def validate_path(self, kind: str, path: list[str]) -> None:
        """Reject unknown fields independently of the presence of runtime values."""
        if path in (["key"], ["value"]):
            return
        if path and path[0] == "host":
            kind, path = "Host", path[1:]
        for index, name in enumerate(path):
            spec = self.kinds.get(kind, {}).get("fields", {}).get(name)
            if name.startswith("_") or spec is None:
                raise QueryError(f"unknown_static_field: {kind}.{name}")
            declared = spec["type"].removesuffix("?")
            if collection_type(declared) and index < len(path) - 1:
                raise QueryError("collection_requires_GET_traversal")
            kind = declared

    def document(self, kinds: list[str] | None = None) -> dict:
        """Provide detailed fields on demand without loading them into every prompt."""
        if kinds and any(kind not in self.kinds for kind in kinds):
            raise QueryError("unknown_schema_kind")
        return {"roots": self.roots, "kinds": {k: v for k, v in self.kinds.items() if not kinds or k in kinds},
                "query_language": "topology-lql", "source": "topology", "query_complete": True}

    def description(self, *, page_size: int | None = None) -> str:
        """Publish a compact typed path catalogue and the direct query grammar."""
        from pathlib import Path

        from nerdush.prompts import load_prompt_file
        guide = load_prompt_file(Path(__file__).resolve().parents[2] / "prompts/topology.yml")
        lines = [guide, "STATIC TYPE CATALOGUE (nested map/list values are traversed with GET):"]
        for name, spec in self.kinds.items():
            if name.endswith("Observation"):
                continue
            lines.append(name + ": " + ", ".join(f"{field}={definition['type']}" for field, definition in spec["fields"].items()))
        if page_size is not None:
            lines.append(f"Model preview: at most {page_size} rows; result_ref retains the complete selection.")
        return "\n".join(lines)
