"""Export the process-resident topology snapshots without refreshing from Redis."""

from __future__ import annotations

import io
import json
import os
import re
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime
from typing import Any, BinaryIO
from zipfile import ZIP_DEFLATED, ZipFile

_SENSITIVE_KEY = re.compile(
    r"password|passwd|passphrase|(?:^|[_-])pass(?:$|[_-])|secret|token|"
    r"credential|private.?key|api.?key|authorization|cookie|community|"
    r"ansible_env|auth_pass|priv_pass",
    re.IGNORECASE,
)
_REDACTED = "[REDACTED]"


def _safe_json(value: Any) -> Any:
    """Convert snapshot values to JSON while masking known credential fields."""

    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _safe_json(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {
            str(key): _REDACTED if _SENSITIVE_KEY.search(str(key)) else _safe_json(item)
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_safe_json(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_safe_json(item) for item in value), key=str)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def write_resident_dump(snapshots: Mapping[str, Any], output: BinaryIO) -> dict[str, Any]:
    """Write every captured snapshot to a compressed archive and return its manifest."""

    graph = snapshots.get("graph")
    identity = snapshots.get("identity")
    cards = snapshots.get("host_cards")
    manifest = {
        "format_version": 1,
        "captured_at": datetime.now(UTC).isoformat(),
        "process_id": os.getpid(),
        "source": "process_memory",
        "redaction": "Known credential and environment fields are masked.",
        "snapshots": {
            "graph": {
                "present": graph is not None,
                "generation": graph.generation if graph else None,
                "nodes": len(graph.graph.get("nodes", [])) if graph else 0,
                "edges": len(graph.graph.get("edges", [])) if graph else 0,
            },
            "identity": {
                "present": identity is not None,
                "generation": identity.generation if identity else None,
                "references": len(identity.references) if identity else 0,
            },
            "host_cards": {
                "present": cards is not None,
                "generation": cards.generation if cards else None,
                "revision": cards.revision if cards else None,
                "cards": len(cards.cards) if cards else 0,
                "documents": len(cards.documents) if cards else 0,
                "services": len(cards.services) if cards else 0,
            },
        },
    }
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for name in ("graph", "identity", "host_cards"):
            with archive.open(f"{name}.json", "w") as member:
                with io.TextIOWrapper(member, encoding="utf-8") as text_output:
                    json.dump(_safe_json(snapshots.get(name)), text_output,
                              ensure_ascii=False, indent=2)
    output.seek(0)
    return manifest
