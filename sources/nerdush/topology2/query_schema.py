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
            "path_rules": "Concatenate declared fields. Maps require an exact key or *. Lists require a zero-based integer or *. Dataset.filesystems is recursive. graph binds Snapshot itself.",
        }

    def description(self) -> str:
        """Embed a complete compact semantic catalogue in the model's tool definition."""
        lines = [
            QUERY_GUIDE,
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
            "References expire after the turn and cannot be used as fresh evidence in later turns.",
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


QUERY_GUIDE = """Read any declared information exclusively from the unified topology2 graph.
This is a deterministic, read-only graph query tool. Use it for topology2 facts,
identity candidates, relationships, inventory, monitoring status, performance
metrics and collection diagnostics. It never falls back to another topology.

Pass one JSON object in request. Operations:
1. {"operation":"schema"} returns the full catalogue without any source read.
   Optional kinds:["Host","MemoryLive"] selects type definitions (bindings and
   roots are still returned). Every field is documented below; discovery is optional.
2. {"operation":"query","from":{"root":"hosts","as":"h"},
   "select":[{"name":"host","value":{"path":"h.name"}}]}.
   Roots are Snapshot fields listed below; root:"graph" binds Snapshot itself.
   A map binds values, a list/set binds elements, a record/scalar binds once.
   Every binding has $key (original map key/list index) and $value (the object).
   Tuple run keys are JSON arrays. Preserve all ambiguous identity candidates.
3. {"operation":"continue","cursor":"..."} retrieves the next page of
   the SAME materialized result and Live observations, without recollection.
   Cursors expire and are restricted to the active request scope. On expiration,
   repeat the original query and treat it as a new observation.

Paths: dotted text for ordinary identifiers, or an array of segments for literal
map keys containing dots/slashes, e.g. ["h","services","HTTPS example.test","live","state"].
Map keys are case-sensitive and exact. Use * to project all items; wildcard
projections return lists, including [] for empty collections. Bind a collection
with a join/quantifier when fields must refer to the SAME item. Never compare
wildcard lists as though they were scalars. Only declared fields are readable.
Select any branch/object to return its complete STATIC contents; Live is read
only when explicitly requested through .live, .metrics or a declared Live alias.

Expressions: exactly one of {path:...}, {literal:...}, or {op:...,args:[...]}.
Binary ops: eq,ne,gt,ge,lt,le,in,contains,starts_with,ends_with,add,sub,mul,div.
Unary ops: not,exists,is_null,len,lower. and/or accept 2+ args. coalesce accepts
1+ args and returns the first known non-null value. lower is explicit (no
implicit case folding). Numeric operations accept numeric values only.
Missing branches/failed Live reads are UNKNOWN, serialized as null with issues;
explicit null is distinct in predicates. exists tests presence (null is present).
Comparisons involving null or UNKNOWN are UNKNOWN, including ne; where keeps
only TRUE. Metadata counts UNKNOWN filters. False, zero and empty are real values.
and/or use three-valued logic. Do not infer health from unavailable values.
Use {op:"any"|"all"|"none",collection:{path:"h.services"},as:"s",where:EXPR}
for correlated predicates. any(empty)=false, all(empty)=true, none(empty)=true.

Pipeline: from -> pre_where (base alias only) -> joins in given order -> where
-> group_by/aggregates OR select -> having (projected row alias r) -> distinct
-> order_by -> page. pre_where permits narrowing static owners before Live reads.
joins:[{from:{path:"h.network.interfaces"},as:"i",type:"left"|"inner",on:EXPR}]
unnests a collection, retaining its keys. A cross-root join uses from:{root:"subnets"}
and MUST have on; specify predicates yourself, no inferred causal relationships.
Left join emits a missing binding when no match; UNKNOWN on is not a match and
is counted. Set an on predicate when traversing a declared reference, e.g.
eq(i.network_id,n.$key). Names, LLDP and shared addresses are observations, not
proof of identity or reachability. The by_* indexes return candidate asset sets;
by_branch has limited indexed depth: traverse actual graph branches for coverage.

Projection select:[{name:"x",value:EXPR},...], preserving requested column order.
Aggregation: group_by:[{name:"platform",value:{path:"h.platform"}}],
aggregates:[{name:"count",op:"count"},{name:"ram",op:"sum",value:{path:"h.hardware.memory.usable_bytes"}}].
Ops: count (rows; optional value counts known non-null), count_distinct, sum,
avg,min,max,collect. Aggregates exclude null/UNKNOWN except collect retains them;
metadata reports omissions per group/column. Joins multiply rows: count_distinct
asset keys for unique hosts. No grouping by Live inferred timestamps. Empty
ungrouped count=0, sum/avg/min/max=null. having uses r.COLUMN paths.
order_by:[{column:"ram",direction:"desc"|"asc"}], null/UNKNOWN always last.
distinct:true removes identical projected rows. page_size optionally reduces
the configured page size. Read next_cursor until delivery_complete=true.

Static generation/collected_at identify the resident graph, not freshness of
every branch: inspect runs and source_failures for collection outcomes. Live
observed_at is read time; last_check is Checkmk's monitoring timestamp. Different
owners are NOT an atomic simultaneous observation. Fields of one owner share
one fresh observation within a query; a new query reads anew. Component sources
retain each contributing service observation and issues. Host state: 0 UP,1 DOWN,
2 UNREACHABLE. Service state: 0 OK,1 WARN,2 CRIT,3 UNKNOWN. Acknowledgement and
downtime do not change measured state. checkmk_native units retain plugin scale;
do not convert or sum unrelated units. Metric Decimal values serialize as
{"decimal":"exact text"}; arithmetic accepts these literals too. MetricSet
Addition/subtraction/multiplication preserve finite decimal digits; repeating
division/average use a decimal precision of at least 28 significant digits.
observations preserves duplicate labels; direct ambiguous label lookup fails.

Results include rows, generation, query_complete, delivery_complete, coverage,
issues, Live provenance, aggregate coverage and next_cursor. query_complete
describes execution/known selected values, not completeness of the source graph.
Limits produce explicit incomplete/error results, never trusted partial totals.
Large cells can be continued as exact JSON text fragments: concatenate parts
by row and offset then parse once. No data is replaced with an LLM summary.
Disabled cache blocks resident data; disabled checkmk blocks Live (static remains
queryable). Schema is always available. No arbitrary Python, SQL, shell or eval.

Example static+Live query after a static RAM prefilter:
{"operation":"query","from":{"root":"hosts","as":"h"},
"pre_where":{"op":"gt","args":[{"path":"h.hardware.memory.usable_bytes"},{"literal":322122547200}]},
"select":[{"name":"host","value":{"path":"h.name"}},
{"name":"used_percent","value":{"path":"h.hardware.memory.live.mem_used_percent"}}]}
"""
