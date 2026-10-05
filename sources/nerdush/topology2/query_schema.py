"""Describe the entire query surface from topology2's existing declarations.

Static fields, units and meanings belong in schema.yml. Named Live queries and
owner bindings belong in queries.yml. This module composes those declarations;
it does not maintain a second inventory of infrastructure fields.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Any

from .catalogue import Catalogue


def collection_type(declared: str) -> tuple[str, str] | None:
    """Return a collection's shape and element type without evaluating code."""
    if declared == "AssetSet":
        return "list", "str"
    match = re.fullmatch(r"(list|map)\[(?:str -> )?([A-Za-z_0-9]+)\]", declared)
    return (match[1], match[2]) if match else None


class QuerySchema:
    """Combine static records, virtual Live fields and parsed metric namespaces."""

    def __init__(self, catalogue: Catalogue) -> None:
        self.catalogue = catalogue
        self.policy = catalogue.document.get("llm", {})
        if not isinstance(self.policy, dict):
            raise ValueError("DuckDB prompt policy must be a mapping")
        required = (
            "guide", "lifecycle", "delivery_limit", "catalogue_heading",
            "bindings_heading", "path_rules", "live_metrics_description",
            "component_metrics_description", "observation_description",
            "owner_metrics_description",
        )
        for name in required:
            if not isinstance(self.policy.get(name), str) or not self.policy[name].strip():
                raise ValueError(f"DuckDB prompt lacks {name}")
        self.policy = {name: self.policy[name].rstrip() for name in required}
        self.kinds = deepcopy(catalogue.declaration.kinds)
        for kind, spec in self.kinds.items():
            if (
                not isinstance(spec.get("description"), str)
                or not spec["description"].strip()
            ):
                raise ValueError(
                    f"topology2 schema lacks a semantic description for {kind}"
                )
            for name, field in spec["fields"].items():
                if (
                    not isinstance(field.get("description"), str)
                    or not field["description"].strip()
                ):
                    raise ValueError(
                        f"topology2 schema lacks a semantic description for {kind}.{name}"
                    )
        self.live_fields: dict[tuple[str, str], str] = {}
        self.bindings: list[dict[str, Any]] = []
        for name, spec in catalogue.live.items():
            for owner, identity in spec["owners"].items():
                self._bind(
                    owner,
                    spec["record"],
                    {
                        field
                        for field, rule in spec["fields"].items()
                        if rule.get("expose", True)
                    },
                    name=name,
                    identity=identity,
                    query=spec["query"],
                    projection=spec["fields"],
                )
        for name, spec in catalogue.components.items():
            for target in spec["targets"]:
                self._bind(
                    target["kind"],
                    spec["record"],
                    set(spec["fields"]),
                    name=name,
                    target=target,
                    commands=spec["commands"],
                    item=spec["item"],
                    projection=spec["fields"],
                )
        for kind in {spec["record"] for spec in catalogue.live.values()}:
            self.kinds[kind]["fields"]["metrics"] = {
                "type": "MetricSet",
                "description": self.policy["live_metrics_description"],
            }
        for kind in {spec["record"] for spec in catalogue.components.values()}:
            self.kinds[kind]["fields"]["metrics"] = {
                "type": "map[str -> MetricSet]",
                "description": self.policy["component_metrics_description"],
            }
        self.roots = self.kinds["Snapshot"]["fields"]

    def _bind(self, owner: str, record: str, exposed: set[str], **binding: Any) -> None:
        """Generate virtual fields using the same owner rules as live.py."""
        fields = self.kinds[owner]["fields"]
        fields["live"] = {
            "type": record,
            "description": self.policy["observation_description"],
        }
        self.live_fields[owner, "live"] = "live"
        for name in sorted(exposed):
            fields[name] = {
                **self.kinds[record]["fields"][name],
                "live_alias": f"live.{name}",
            }
            self.live_fields[owner, name] = name
        metric_type = "map[str -> MetricSet]" if "commands" in binding else "MetricSet"
        fields["metrics"] = {
            "type": metric_type,
            "description": self.policy["owner_metrics_description"],
        }
        self.live_fields[owner, "metrics"] = "metrics"
        self.bindings.append(
            {"owner": owner, "record": record, "exposed": sorted(exposed), **binding}
        )

    def document(self) -> dict[str, Any]:
        """Return every field, semantic description and binding without reading Live."""
        return {
            "roots": self.roots,
            "kinds": self.kinds,
            "live_bindings": self.bindings,
            "sql_relations": {
                kind: re.sub(r"(?<!^)(?=[A-Z])", "_", kind).lower()
                for kind in self.kinds
                if kind not in {"Snapshot", "AssetSet"}
            },
            "path_rules": self.policy["path_rules"],
        }

    def description(self, *, page_size: int | None = None) -> str:
        """Embed a complete compact semantic catalogue in the model's tool definition."""
        lines = [self.policy["guide"]]
        if page_size is not None:
            lines.append(self.policy["delivery_limit"].format(page_size=page_size))
        lines.extend([self.policy["lifecycle"], self.policy["catalogue_heading"]])
        for kind, spec in self.kinds.items():
            lines.append(f"{kind}: {spec['description']}")
            for name, field in spec["fields"].items():
                # Alias semantics/types are defined once in the referenced Live record.
                if "live_alias" in field:
                    continue
                metadata = {
                    key: value for key, value in field.items() if key != "description"
                }
                lines.append(
                    f"  {name} {json.dumps(metadata, ensure_ascii=False, separators=(',', ':'))}: {field['description']}"
                )
        grouped = {}
        for binding in self.bindings:
            key = binding["name"]
            group = grouped.setdefault(
                key,
                {
                    k: v
                    for k, v in binding.items()
                    if k not in {"owner", "target", "identity"}
                },
            )
            group.setdefault("owners", []).append(
                {
                    k: v
                    for k, v in binding.items()
                    if k in {"owner", "target", "identity"}
                }
            )
        lines.append(
            self.policy["bindings_heading"] + " "
            + json.dumps(grouped, ensure_ascii=False, separators=(",", ":"))
        )
        return "\n".join(lines)
