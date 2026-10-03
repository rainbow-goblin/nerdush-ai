"""Project known source text formats declared in queries.yml into schema records."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .normalization import clean


@dataclass(frozen=True, slots=True)
class DescriptionProjection:
    """Keep source text and report conflicting parses instead of selecting one arbitrarily."""

    values: dict[str, str]
    issues: tuple[str, ...] = ()


def validate_description(spec: Any, declaration, *, record: str) -> None:
    """Reject undeclared outputs and invalid regex/group references at catalogue load."""
    if (not isinstance(spec, dict) or set(spec) != {"record", "subtree", "field", "rules"}
            or spec["record"] != record
            or any(not isinstance(spec[k], str) or not spec[k] for k in ("subtree", "field"))
            or not isinstance(spec["rules"], list) or not spec["rules"]):
        raise ValueError("invalid description projection")
    fields = declaration.kinds[record]["fields"]
    if fields.get("description", {}).get("type") != "str":
        raise ValueError("description projection must preserve text in a declared description field")
    for rule in spec["rules"]:
        if (not isinstance(rule, dict) or set(rule) != {"pattern", "fields"}
                or not isinstance(rule["pattern"], str)
                or not isinstance(rule["fields"], dict) or not rule["fields"]):
            raise ValueError("invalid description rule")
        pattern = re.compile(rule["pattern"])
        for name, value in rule["fields"].items():
            if (fields.get(name, {}).get("type") != "str" or not isinstance(value, str) or not value
                    or value.startswith("$") and value[1:] not in pattern.groupindex):
                raise ValueError("description rule must reference declared text fields and regex groups")


def project_description(tree: Any, spec: dict) -> DescriptionProjection:
    """Parse only full matches of known formats, retaining their complete source description."""
    from .collectors import ipairs

    text = clean(ipairs(tree, spec["subtree"]).get(spec["field"]))
    if not text:
        return DescriptionProjection({})
    candidates: dict[str, set[str]] = {}
    matched = False
    for rule in spec["rules"]:
        match = re.fullmatch(rule["pattern"], text)
        if match is None:
            continue
        matched = True
        for name, reference in rule["fields"].items():
            value = clean(match[reference[1:]]) if reference.startswith("$") else reference
            if value:
                candidates.setdefault(name, set()).add(value)
    values = {name: next(iter(items)) for name, items in candidates.items() if len(items) == 1}
    if matched:
        values["description"] = text
    issues = tuple(f"{spec['record']}.{name}: conflicting description projections"
                   for name, items in candidates.items() if len(items) > 1)
    return DescriptionProjection(values, issues)
