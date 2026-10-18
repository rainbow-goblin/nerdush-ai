"""Allocate distinct keys for source observations without merging by name/MAC."""

from __future__ import annotations

from collections import Counter
import re
from typing import Any

from .normalization import clean, normalize
from .schema import Declaration


def distinct_keys(names: list[str], rows: list[Any]) -> list[str]:
    """Disambiguate repeated labels using source indexes, then row positions.

    Unique names keep their existing keys. Repeated names receive an explicit
    index suffix on every observation, so reordering distinct indexed rows does
    not decide which record is retained. A row suffix handles repeated/missing
    indexes without fabricating a hardware identifier.
    """

    counts = Counter(names)
    reserved = set(names)
    used: set[str] = set()
    keys = []
    for position, (name, row) in enumerate(zip(names, rows, strict=True)):
        key = name
        if counts[name] > 1:
            index = row.get("index", row.get("snmp_index")) if isinstance(row, dict) else None
            context = row.get("source_context") if isinstance(row, dict) else None
            context = re.sub(r"[^A-Za-z0-9_+-]", "_", context) if isinstance(context, str) else ""
            suffix = f"if{index}" if type(index) is int and index > 0 else ("observation" if context else f"row{position}")
            if context:
                suffix = f"{context}/{suffix}"
            key = f"{name}/{suffix}"
            if key in reserved or key in used:
                key = f"{key}/row{position}"
            while key in reserved or key in used:
                key += "/observation"
        used.add(key)
        keys.append(key)
    return keys


def interface_observations(tree_rows: list[Any], kind: str, declaration: Declaration | None,
                           platform: str):
    """Normalize every interface and retain field diagnostics alongside it."""

    results = [normalize(row, kind, declaration, source="checkmk.interface", platform=platform)
               for row in tree_rows]
    names = [clean(result.key) or f"ifrow{index}" for index, result in enumerate(results)]
    keys = distinct_keys(names, tree_rows)
    for index, (row, result, name, key) in enumerate(zip(tree_rows, results, names, keys, strict=True)):
        value = dict(result.value)
        if isinstance(row, dict):
            value["name"] = name
        issues = list(result.issues)
        # Zero ifPhysAddress is normal for interfaces without a hardware MAC.
        if isinstance(row, dict) and value.get("kind") != "physical" and row.get("phys_address") == "00:00:00:00:00:00":
            issues = [issue for issue in issues if ".mac:" not in issue]
        if issues:
            value["issues"] = issues
        yield index, row, key, value, issues
