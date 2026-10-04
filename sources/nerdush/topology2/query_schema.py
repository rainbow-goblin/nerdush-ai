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
                "description": "Parsed performance data; exact decimals, duplicate labels and parse issues are retained.",
            }
        for kind in {spec["record"] for spec in catalogue.components.values()}:
            self.kinds[kind]["fields"]["metrics"] = {
                "type": "map[str -> MetricSet]",
                "description": "Source service description to its parsed metrics; namespaces remain separate.",
            }
        self.roots = self.kinds["Snapshot"]["fields"]

    def _bind(self, owner: str, record: str, exposed: set[str], **binding: Any) -> None:
        """Generate virtual fields using the same owner rules as live.py."""
        fields = self.kinds[owner]["fields"]
        fields["live"] = {
            "type": record,
            "description": "Fresh request-time observation; selecting the static owner alone does not read Live.",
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
            "description": "Parsed metrics from this owner's fresh Live observation.",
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
            "path_rules": "DuckDB structs use dotted fields; maps use exact ['key']; lists use one-based [index]. Recursive edges are JSON and have typed descendant rows joined through parent_ref. graph is the Snapshot relation.",
        }

    def description(self) -> str:
        """Embed a complete compact semantic catalogue in the model's tool definition."""
        lines = [
            QUERY_GUIDE,
            (
                "\nE0 RESULT LIFECYCLE: Every query returns result_ref, an immutable, request-scoped selection. "
                "Use this reference in the final presentation declaration; the renderer reads the full rows, "
                "including rows not delivered in the first page. This is not proof that you reviewed those rows. "
                "Use operation=continue with next_cursor to review subsequent graph pages without new Live reads. "
                "If a result was split into evidence parts or moved out of the context window, call this SAME tool "
                "with {operation:read_result,evidence_refs:<exact evidence reference>,start_part:1,max_parts:4}; "
                "advance the returned next_part. These reads only access this turn's query_topology2 results. "
                "Fragments are exact JSON slices; do not treat them as complete rows. "
                "query_complete describes evaluation; delivery_complete describes page delivery. "
                "Report partial coverage, errors and UNKNOWN explicitly. Narrow projections, filter early, "
                "use graph joins and code-computed aggregates for large sets. Never invent unavailable fields. "
                "No legacy inventory, Discovery, cards or snapshots are fallback sources. "
                "References expire after the turn and cannot be used as fresh evidence in later turns."
            ),
            "\nCOMPLETE TOPOLOGY2 FIELD CATALOGUE (type references compose all paths):",
        ]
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
            "LIVE BINDINGS AND DIRECT ALIASES (exposed names share the referenced record's field types and meanings): "
            + json.dumps(grouped, ensure_ascii=False, separators=(",", ":"))
        )
        return "\n".join(lines)


QUERY_GUIDE = """Query the sole resident topology2 graph using DuckDB SQL, exclusively.
Pass request as one typed JSON plan. Operations: schema, query, continue, read_result.
Query: {"operation":"query","sql":"SELECT name, hardware.memory.usable_bytes AS ram_bytes FROM hosts",
"parameters":[],"live":{"sql":"SELECT ref FROM hosts WHERE name = ?","parameters":["alpha"]},
"summaries":{"totals":{"sql":"SELECT count(*) AS inputs, count(hardware.memory.usable_bytes) AS known, sum(hardware.memory.usable_bytes) AS ram_bytes FROM hosts"}}}.
Omit live for static-only questions. Each SQL statement has its own positional
parameters. One SELECT or WITH per statement; SQL is read-only, external files,
network and extensions are disabled. Joins, nested structs/maps/lists, recursive
CTEs, expressions, grouping, ordering and aggregates use native DuckDB semantics.

Every static record kind has a snake_case relation (Host -> host, Service -> service,
ZfsPool -> zfs_pool). Snapshot root names are relations too (hosts, runs,
by_name, subnets, monitoring_targets, etc.); graph contains one Snapshot row.
Record rows have ref, parent_ref, host_ref and key, plus declared static fields.
Nested records include ref; use hardware.memory.ref to join memory_live.ref.
Map lookup: services['literal.key.with.dots']; list indexing is ONE-based.
Root scalar maps have key (JSON, retaining compound keys) and value columns.
Recursive branches remain complete JSON at the recursive edge AND typed rows
in their kind relation: use Dataset rows (dataset) with parent_ref and recursive
CTEs to traverse all descendants. No field aliases invoke Live during SQL.

live.sql selects a single ref column from STATIC relations, optionally UNIONing
host, service and component refs. Filter and resolve all identity candidates
inside this SQL, never by a cascade of tool calls. These refs are deduplicated;
real named source queries run in bounded batches BEFORE final SQL and summaries.
Repeated component/service sources are read once in this plan. No SQL UDF reads
monitoring. Final SELECTs all see the same observations. Live relations have the
record's snake_case name: host_live, service_live, memory_live, cpu_live, etc.
Each has ref (owner reference), data_state, reason, and the declared record fields.
An unrequested owner has NO live row; LEFT JOIN and coalesce(data_state,
'not_collected') distinguish it. Requested rows have present, absent (confirmed
no monitoring object), not_collected (disabled source/missing binding), or failed.
A field marked not_applicable would require explicit source evidence; null alone
never proves absence or inapplicability. Static states incorporate the matching collector Run. A null with no successful
collection is not_collected; absent means the collector recorded no observation,
not proof that a physical object cannot exist. value_states also exposes
collection_state, source_ref (asset/function), observed_at, attempted_at and
value_retained, preserving older values after failed/partial collection.
value_states(ref,field,data_state,reason) records static and observed field states;
Live field names have live. prefix. provenance(ref,source_ref,source,observed_at,
last_check,issues) records contributing source observations. runs and graph
collection diagnostics provide static provenance and collector outcomes.

SQL NULL has SQL three-valued logic and aggregates usually omit NULL. Never
interpret a NULL or omitted row as healthy, absent, zero, or not_applicable.
For claims over incomplete data include count(*) inputs, count(value) known,
count(*)-count(value) unknown and availability states in summaries/results.
For Live filters include a summary of unavailable observations BEFORE filtering
by state. Tool coverage reports requested owner states, field issues and source
batch reads, independent of final SQL filtering. query_complete=false signals
requested Live gaps; query_complete=true does not assert every nullable static
field was collected. summaries are code-computed results, not model arithmetic.
DECIMAL inputs, sums and products retain exact digits subject to DuckDB's type
rules. Native division/AVG may return DOUBLE; do not describe these as exact
decimal arithmetic. Decimals are exact {decimal:"..."} in output; values outside DuckDB's 38-digit
capacity are rejected, never rounded silently. Preserve units from the catalogue.

Use one complete plan for each substantive question: static selection -> batch
Live -> final SQL plus summaries. Mechanical cascades for identity lookup,
per-host reads, joins, totals or pagination are forbidden. The renderer consumes
ALL rows via result_ref even when only the first page enters model context.
Use continuation/evidence parts only when actual human-required reasoning needs
unseen rows. A new tool query is allowed for a genuinely new investigation step
or to correct a rejected query; do not repeat collection to construct a table.
"""
