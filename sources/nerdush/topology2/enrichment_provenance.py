"""Expose retained graph evidence through the existing observation standard."""
from __future__ import annotations

import json
from bisect import bisect_left
from uuid import uuid4

from nerdush.observations.adapters import assess_groups
from nerdush.observations.lineage import expression_paths
from nerdush.observations.records import Origin


def source_cells(snapshot, result, lineage, *, budget=None):
    """Find every measured operand used by projected and aggregated cells."""
    dependencies = result.pop("_column_dependencies", {})
    origins_by_host = {}
    for (host, branch), origins in snapshot.inventory_origins.items():
        for leaf, origin in origins.items():
            if budget:
                budget.check()
            origins_by_host.setdefault(host, {})[f"{branch}.{leaf}".strip(".")] = origin
    ordered_paths = {host: sorted(origins) for host, origins in origins_by_host.items()}
    cells = {}
    for index, owners in enumerate(lineage):
        for label, expression in result.get("column_paths", {}).items():
            paths = dependencies.get(label, expression_paths(expression))
            selected = {}
            for owner in owners:
                for path in paths:
                    if budget:
                        budget.check()
                    parts = path.split(".")
                    base = owner["path"]
                    if parts[0] == "host":
                        parts.pop(0)
                        base = ""
                    elif parts[0] in owner["ancestors"]:
                        base = owner["ancestors"][parts.pop(0)]
                    elif parts[0] == "parent":
                        depth = 0
                        while parts and parts[0] == "parent":
                            parts.pop(0)
                            depth += 1
                        if depth > len(owner["parents"]):
                            continue
                        base = owner["parents"][depth - 1]
                    canonical = ".".join([base, *parts]).strip(".")
                    origins = origins_by_host.get(owner["host"], {})
                    candidates = []
                    current = canonical
                    while current:
                        if current in origins:
                            # List-valued observations cover the selected child
                            # row as well as the entire list projection.
                            candidates.append(origins[current])
                            break
                        current = current.rpartition(".")[0]
                    prefix = canonical + "." if canonical else ""
                    ordered = ordered_paths.get(owner["host"], [])
                    position = bisect_left(ordered, prefix)
                    while position < len(ordered) and ordered[position].startswith(prefix):
                        if budget:
                            budget.check()
                        candidates.append(origins[ordered[position]])
                        position += 1
                    for origin in candidates:
                        for contribution in origin.get("contributors", [origin]):
                            selected[json.dumps(contribution, sort_keys=True)] = contribution
            if selected:
                cells.setdefault(str(index), {})[label] = list(selected.values())
    return cells


def attach(result, policy, cells):
    """Reuse Origin, cell overrides and freshness assessments for static facts."""
    observations = result["observations"]
    groups = observations["groups"]
    identities = {}
    for row, columns in cells.items():
        override = observations["row_overrides"].setdefault(row, {})
        for column, origins in columns.items():
            evidence = []
            for retained in origins:
                identity = json.dumps(retained, sort_keys=True)
                key = identities.get(identity)
                if key is None:
                    key = "obs:" + uuid4().hex
                    identities[identity] = key
                    source = retained["source"]
                    freshness_age = retained.get("freshness_max_age_seconds")
                    if freshness_age is None and policy:
                        freshness_age = policy.freshness_max_age_seconds.get(source,
                            policy.freshness_max_age_seconds.get("checkmk") if source == "check_mk" else None)
                    groups[key] = Origin(evidence_id=key, source=source,
                        attempted_at=retained["attempted_at"], collected_at=retained["observed_at"],
                        source_observed_at=retained["observed_at"], acquisition="resident",
                        freshness_max_age_seconds=freshness_age,
                        reason="retained partial inventory observation" if retained["state"] == "partial" else None).as_dict()
                evidence.append(key)
            override.setdefault("cells", {}).setdefault(column, {})["evidence_ids"] = evidence
    observations["assessments"] = assess_groups(groups)
    return result
