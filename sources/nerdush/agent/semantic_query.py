"""Evaluate source-independent selection predicates before model delivery."""

from __future__ import annotations

import json
import operator
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from nerdush.semantic_catalog import SemanticFieldCatalog

from .context_broker import SemanticPredicate
from .semantic_projection import Projection

_NUMBER = re.compile(r"^\s*([\d.]+)\s*([kmgtp]?i?b|[kmgtp]?b|mb)?\s*$", re.I)
_SCALE = {"b": 1, "kb": 1000, "mb": 1000**2, "gb": 1000**3,
          "tb": 1000**4, "kib": 1024, "mib": 1024**2,
          "gib": 1024**3, "tib": 1024**4}
_COMPARE = {"gt": operator.gt, "gte": operator.ge,
            "lt": operator.lt, "lte": operator.le}


@dataclass(frozen=True)
class QueryResult:
    projection: Projection
    status: dict[str, str]


# Produce bytes for the agent's evidence workflow.
def _bytes(value: object, unit: str = "") -> float | None:
    text = f"{value} {unit}".strip()
    match = _NUMBER.fullmatch(text)
    if match is None:
        return None
    suffix = (match.group(2) or "").casefold()
    return float(match.group(1)) * _SCALE.get(suffix, 1)


# Produce matches for the agent's evidence workflow.
def _matches(value: object, predicate: SemanticPredicate, *, path: str = "") -> bool | None:
    if predicate.operator == "exists":
        return value is not None and str(value).strip() != ""
    if predicate.value is None:
        return None
    if predicate.operator in _COMPARE:
        actual = _bytes(value, "mb" if path.endswith("memory_mb") or path.endswith("memtotal_mb") else "")
        expected = _bytes(predicate.value, predicate.unit)
        if actual is None or expected is None:
            return None
        return _COMPARE[predicate.operator](actual, expected)
    left, right = str(value).casefold(), str(predicate.value).casefold()
    return right in left if predicate.operator == "contains" else left == right


def _observed_values(observation: Mapping[str, Any]) -> dict[str, list[tuple[object, str]]]:
    """Keep values with their dimension identity, never join by host alone."""

    if isinstance(observation.get("devices"), list):
        return {
            str(item["device"]): [(item.get("value"), "")]
            for item in observation["devices"]
            if isinstance(item, Mapping) and item.get("device") is not None
        }
    if observation.get("field", "").startswith("host.storage.device."):
        # A flat collector value cannot be assigned to a particular device.
        return {}
    return {"": [(item.get("value"), str(item.get("path") or ""))
                 for item in observation.get("values", [])
                 if isinstance(item, Mapping)]}


def evaluate_semantic_query(
    projection: Projection,
    *,
    catalog: SemanticFieldCatalog,
    predicates: Sequence[SemanticPredicate],
    targets: Sequence[str],
) -> QueryResult:
    """Return match, proven absence, or unknown for each target.

    An observed scalar closes its condition. A collection only closes a
    negative condition when its enumeration exists and every member has the
    compared attribute; absence of an inventory is never a negative answer.
    """

    supported = [(catalog.resolve(item.field), item) for item in predicates]
    compiled = [(resolved[0], resolved[1], item) for resolved, item in supported
                if resolved is not None]
    if not compiled or len(compiled) != len(predicates):
        return QueryResult(projection, {})
    payload = json.loads(projection.payload)
    observations = payload.get("observations", [])
    by_host: dict[str, dict[str, Mapping[str, Any]]] = defaultdict(dict)
    for row in observations:
        by_host[str(row.get("host"))][str(row.get("field"))] = row
    enumerations = projection.enumerations or {}
    status: dict[str, str] = {}
    selected_rows: list[dict[str, Any]] = []
    covered = set(projection.covered)
    for host in targets:
        host_rows = by_host.get(host, {})
        entity_groups: dict[str, list[tuple[str, Any, SemanticPredicate]]] = defaultdict(list)
        for field, definition, item in compiled:
            if len(definition.dimensions) > 1:
                entity_groups[definition.dimensions[1]].append((field, definition, item))
        scalar_predicates = [(field, item) for field, definition, item in compiled
                             if len(definition.dimensions) <= 1]
        scalar_failed = False
        scalar_unknown = False
        for field, item in scalar_predicates:
            row = host_rows.get(field)
            if row is None:
                scalar_unknown = True
                continue
            comparisons = [_matches(value, item, path=path)
                           for values in _observed_values(row).values()
                           for value, path in values]
            if True not in comparisons and None in comparisons:
                scalar_unknown = True
            elif True not in comparisons:
                scalar_failed = True
        matched_entities: dict[str, set[str]] = {}
        entity_unknown = False
        entity_absent = False
        for dimension, entity_predicates in entity_groups.items():
            # The catalog binding determines which inventory collection must
            # have been enumerated by the source, not a device-specific rule.
            collection = next((path.split(".")[1] for field, definition, _ in entity_predicates
                               for binding in definition.bindings.values()
                               for path in binding.result_paths
                               if path.startswith("facts.") and ".*" in path), "")
            members = enumerations.get(host, {}).get(collection)
            available = {field: _observed_values(host_rows[field])
                         for field, _, _ in entity_predicates if field in host_rows}
            matches: set[str] = set()
            group_unknown = members is None
            if members is None:
                members = sorted({member for values in available.values() for member in values})
            for member in members:
                results = []
                for field, _, item in entity_predicates:
                    values = available.get(field, {}).get(member)
                    if values is None:
                        results.append(None)
                    else:
                        comparisons = [_matches(value, item, path=path)
                                       for value, path in values]
                        results.append(True if True in comparisons else
                                       None if None in comparisons else False)
                if all(result is True for result in results):
                    matches.add(member)
                elif None in results and False not in results:
                    group_unknown = True
            matched_entities[dimension] = matches
            if not matches:
                entity_unknown |= group_unknown
                entity_absent |= not group_unknown
        if scalar_failed or entity_absent:
            outcome = "absent"
        elif scalar_unknown or entity_unknown:
            outcome = "unknown"
        else:
            outcome = "matched"
        status[host] = outcome
        if outcome != "unknown":
            covered.update((host, field) for field, _, _ in compiled)
        else:
            covered.difference_update((host, field) for field, _, _ in compiled)
        if outcome == "matched":
            for row in observations:
                if row.get("host") != host:
                    continue
                field_dimension = next(
                    (dimension for dimension, group in entity_groups.items()
                     if row.get("field") in {field for field, _, _ in group}),
                    "",
                )
                if field_dimension:
                    reduced = dict(row)
                    reduced["devices"] = [device for device in row.get("devices", [])
                                          if str(device.get("device")) in matched_entities[field_dimension]]
                    if reduced["devices"]:
                        selected_rows.append(reduced)
                else:
                    selected_rows.append(row)
    payload["observations"] = selected_rows
    payload["selection"] = {
        "status_by_host": status,
        "matched_hosts": [host for host in targets if status.get(host) == "matched"],
        "absent_count": sum(value == "absent" for value in status.values()),
        "unknown_hosts": [host for host in targets if status.get(host) == "unknown"],
    }
    return QueryResult(
        Projection(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str),
                   frozenset(covered), projection.dimensional_gaps, projection.enumerations),
        status,
    )
