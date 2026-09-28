"""Typed, request-local evidence projection records."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class Status(StrEnum):
    PRESENT = "present"
    NOT_REQUESTED = "not_requested"
    NOT_APPLICABLE = "not_applicable"
    SOURCE_FAILED = "source_failed"
    FILTERED_OUT = "filtered_out"
    ABSENT_BY_STATE = "absent_by_state"
    STALE = "stale"
    TRUNCATED = "truncated"
    UNMAPPED = "unmapped"


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    evidence_id: str
    source: str
    observed_at: str
    payload_hash: str = ""


@dataclass(frozen=True, slots=True)
class Remedy:
    tool: str
    arguments: dict[str, Any]
    blocked_by: str = ""


@dataclass(frozen=True, slots=True)
class Leaf:
    path: str
    target: str
    status: Status
    value: Any = None
    unit: str | None = None
    reason: str = ""
    provenance: tuple[EvidenceRef, ...] = ()
    remedy: Remedy | None = None
    source_value: Any = None

    # Produce as dict for this module's workflow.
    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "target": self.target,
            "status": self.status.value,
            "value": self.value,
            "unit": self.unit,
            "reason": self.reason or None,
            "provenance": [asdict(item) for item in self.provenance],
            "remedy": asdict(self.remedy) if self.remedy is not None else None,
            "source_value": self.source_value,
        }


@dataclass(frozen=True, slots=True)
class SourceResult:
    source: str
    section: str
    payload: Any = None
    provenance: tuple[EvidenceRef, ...] = ()
    error: str = ""


@dataclass(slots=True)
class Projection:
    targets: tuple[str, ...]
    paths: tuple[str, ...]
    records: dict[str, dict[str, Leaf]] = field(default_factory=dict)
    unmapped: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    SCHEMA = "nerdush-evidence-projection/v1"

    # Produce as dict for this module's workflow.
    def as_dict(self) -> dict[str, Any]:
        returned = sum(len(items) for items in self.records.values())
        expected = len(self.targets) * len(self.paths)
        return {
            "schema": self.SCHEMA,
            "targets": list(self.targets),
            "paths": list(self.paths),
            "records": {
                target: {path: leaf.as_dict() for path, leaf in items.items()}
                for target, items in self.records.items()
            },
            "unmapped": self.unmapped,
            "coverage": {
                "complete": returned == expected,
                "expected_leaves": expected,
                "returned_leaves": returned,
                "symmetric": all(
                    tuple(items) == self.paths for items in self.records.values()
                ),
            },
        }
