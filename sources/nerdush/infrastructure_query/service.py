"""Extended LQL over the resident graph and the direct Livestatus socket.

The source registry is deliberately small: collectors must register an adapter
before they can be selected. Configuration controls priority, never grants a
collector capability that is not installed. A failed or empty source read is
not evidence that an object does not exist in the other sources.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Callable

from nerdush.observations.adapters import compose_observations, normalize_result
from nerdush.topology2.query_common import QueryError

from .problems import read_problems


_GET = re.compile(r"GET ([A-Za-z_][A-Za-z0-9_.]*)\Z")
_HEADER = re.compile(r"([A-Za-z][A-Za-z0-9]*): *(.*)\Z")
_PROBLEM_HEADERS = {"Severity", "Actionable", "Host", "Freshness"}
_GRAPH_HEADERS = {
    "Columns", "Filter", "And", "Or", "Negate", "Stats", "StatsAnd",
    "StatsOr", "StatsNegate", "StatsGroupBy", "OrderBy", "Limit",
}
_SOURCE_NAMES = {"redis": "cache", "cache": "cache", "checkmk": "checkmk"}


@dataclass(frozen=True)
class Request:
    path: str
    query: str
    freshness: str
    headers: tuple[tuple[str, str], ...]


def parse(query: str, max_bytes: int) -> Request:
    """Remove only extension headers; preserve native LQL filters and grouping."""
    if not isinstance(query, str) or len(query.encode("utf-8")) > max_bytes:
        raise ValueError("query_bytes_limit")
    lines = query.replace("\r\n", "\n").strip("\n").split("\n")
    head = _GET.fullmatch(lines[0])
    if head is None:
        raise ValueError("Expected one read-only GET <collection> request")
    headers: list[tuple[str, str]] = []
    native = [lines[0]]
    freshness = "auto"
    for line in lines[1:]:
        match = _HEADER.fullmatch(line)
        if match is None:
            raise ValueError("Each line after GET must contain one LQL header")
        name, value = match.groups()
        if name == "Freshness":
            if freshness != "auto" or value not in {"auto", "snapshot", "live"}:
                raise ValueError("Freshness must appear once with auto, snapshot or live")
            freshness = value
        else:
            headers.append((name, value))
            native.append(line)
    return Request(head[1], "\n".join(native), freshness, tuple(headers))


def issue(source: str, code: str, message: str, *, stage: str = "fetch") -> dict:
    """Keep the original source message intact through fallback and presentation."""
    record = {"source": source, "stage": stage, "code": code, "message": message}
    if code in {"source_failed", "source_disabled"}:
        record["error"] = message
    return record


class InfrastructureQueryService:
    """Select capable sources by configured rank, then retain one complete view."""

    def __init__(
        self,
        graph,
        live,
        repository,
        *,
        priority: list[str] | tuple[str, ...],
        enabled: Callable[[str], bool],
    ) -> None:
        self.graph, self.live, self.repository = graph, live, repository
        self.priority = tuple(dict.fromkeys(_SOURCE_NAMES.get(name, name) for name in priority))
        self.enabled = enabled
        self._host_live_columns: frozenset[str] | None = None
        self._schema_lock = asyncio.Lock()

    async def query(self, query: str, *, scope: str) -> dict:
        try:
            request = parse(query, self.graph.limits.max_query_bytes)
        except ValueError as exc:
            return self._failure(issue("query", "invalid_query", str(exc), stage="parse"))
        if request.path == "schema":
            if request.headers or request.freshness != "auto":
                return self._failure(issue("query", "invalid_schema_request", "GET schema accepts no headers", stage="parse"))
            document = self.graph.schema.document()
            return {"schema": "nerdush-infrastructure-query/v1", "catalog": document,
                    "sources": [
                        {"name": name, "registered": name in {"cache", "checkmk"},
                         "enabled": self.enabled(name)}
                        for name in self.priority
                    ],
                    "live_discovery": "GET columns\\nColumns: name description\\nFilter: table = hosts",
                    "rows": [], "source_attempts": [], "availability": "present",
                    "query_complete": True, "issues": []}
        if request.path == "problems":
            return await self._problems(request, scope=scope)
        if request.path == "result":
            references = [value for name, value in request.headers if name == "ResultRef"]
            if len(references) != 1 or request.freshness != "auto":
                return self._failure(issue("query", "invalid_result_reference",
                                           "GET result requires one ResultRef and no Freshness", stage="parse"))
            local = "\n".join(["GET result", *(f"{name}: {value}" for name, value in request.headers
                                                 if name != "ResultRef")])
            result = await self.graph.query(
                {"operation": "result", "result_ref": references[0], "query": local},
                scope=scope, static_enabled=self.enabled("cache"), live_enabled=self.enabled("checkmk"),
            )
            if result.get("error"):
                return self._failure(issue("retained", "query_failed", str(result["error"]), stage="execute"),
                                     attempted=["retained"])
            return {**result, "schema": "nerdush-infrastructure-query/v1",
                    "source_attempts": ["retained"], "issues": result.get("issues", []),
                    "availability": "present" if result.get("total_rows", len(result.get("rows", [])))
                    else "absent" if result.get("query_complete") else "unknown"}
        if any(name not in _GRAPH_HEADERS for name, _ in request.headers):
            return self._failure(issue("query", "unsupported_header", "Unsupported LQL header", stage="parse"))
        mixed = await self._mixed_hosts(request, scope=scope)
        if mixed is not None:
            return mixed
        available = []
        if request.path.split(".")[0] in self.graph.schema.roots and request.freshness != "live":
            available.append("cache")
        # Livestatus owns flat table names. Its native parser validates each
        # table and field; no fixed list here changes when Checkmk grows.
        if "." not in request.path and request.freshness != "snapshot":
            available.append("checkmk")
        if not available:
            return self._failure(issue("query", "unknown_collection",
                                       f"No registered source for {request.path}", stage="plan"))
        ranked = [name for name in self.priority if name in available]
        if not ranked:
            return self._failure(issue("query", "no_ranked_source",
                                       "No eligible source appears in the configured priority", stage="plan"))
        issues: list[dict] = []
        incompatible: list[dict] = []
        attempted: list[str] = []
        results: list[dict] = []
        previews: list[dict] = []
        columns = self._projected_columns(request)
        fleet_union = bool(columns) and request.path == "hosts" and not any(
            name in {"Filter", "Limit", "Stats"} for name, _ in request.headers
        )
        for name in ranked:
            if not self.enabled(name):
                issues.append(issue(name, "source_disabled", f"{name} is disabled in config", stage="plan"))
                continue
            attempted.append(name)
            preview = await self._read(name, request, scope)
            result = self._full(preview, scope)
            if result.get("error"):
                code = ("unsupported_by_source" if str(result["error"]).startswith(
                    ("unknown_static_field", "invalid_request", "unsupported_header")
                ) else "source_failed")
                record = issue(name, code, str(result["error"]))
                (incompatible if code == "unsupported_by_source" else issues).append(record)
                continue
            results.append(result)
            previews.append(preview)
            if result.get("issues"):
                issues.extend(self._source_issues(name, result["issues"]))
            if (result.get("rows") and result.get("query_complete", False)
                    and not self._has_gap(result["rows"], columns) and not fleet_union):
                break
            # A successful empty selection can mean a missing asset in only this
            # source. A partial selection cannot establish completeness either.
        if not results:
            return self._failure(*issues, *incompatible, attempted=attempted)
        result = self._combine(results, issues=issues) if len(results) > 1 else dict(results[0])
        result["schema"] = "nerdush-infrastructure-query/v1"
        result["issues"] = issues
        result["source_attempts"] = attempted
        if any(entry["code"] in {"source_failed", "source_disabled"} for entry in issues):
            result["query_complete"] = False
        if results and self._has_gap(result.get("rows", []), columns):
            result["query_complete"] = False
        result["availability"] = (
            "present" if result.get("rows") else
            "absent" if result.get("query_complete") and len(attempted) == len(ranked)
                        and not any(entry["code"] in {"source_failed", "source_disabled"} for entry in issues) else
            "unknown"
        )
        if len(results) > 1:
            try:
                return self.graph.retain_report(
                    result, scope=scope,
                    replace_refs=tuple(item["result_ref"] for item in results if item.get("result_ref")),
                )
            except QueryError as exc:
                return self._failure(*issues, issue("query", "result_limit", str(exc), stage="retain"),
                                     attempted=attempted)
        # The original result_ref already points to the complete rows; return
        # only its bounded preview instead of echoing the full materialization.
        return {**previews[0], "schema": result["schema"], "issues": issues,
                "source_attempts": attempted, "availability": result["availability"],
                "query_complete": result["query_complete"]}

    async def _live_host_fields(self) -> frozenset[str]:
        """Discover Checkmk columns once; do not hard-code a second field list."""
        if self._host_live_columns is not None:
            return self._host_live_columns
        async with self._schema_lock:
            if self._host_live_columns is None:
                result = await self.live.query(
                    "GET columns\nColumns: name\nFilter: table = hosts")
                if result.get("error"):
                    raise ValueError(str(result["error"]))
                self._host_live_columns = frozenset(
                    row["name"] for row in result.get("rows", [])
                    if isinstance(row, dict) and isinstance(row.get("name"), str)
                )
            return self._host_live_columns

    async def _mixed_hosts(self, request: Request, *, scope: str) -> dict | None:
        """Push down narrow source columns and evaluate a mixed host query locally."""
        if (request.path != "hosts" or request.freshness != "auto"
                or not self.enabled("cache") or not self.enabled("checkmk")
                or self.live is None):
            return None
        static = self.graph.schema.kinds.get("Host", {}).get("fields", {})
        projected = next((value for key, value in request.headers if key == "Columns"), "")
        clauses = [name for name, _ in request.headers if name in {"Filter", "Stats", "OrderBy"}]
        if not projected and not clauses:
            return None
        tokens = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_.]*\b",
                            "\n".join([projected, *(value for key, value in request.headers
                                                       if key in {"Filter", "Stats", "OrderBy"})])))
        graph_roots = {token.split(".")[0] for token in tokens if token.split(".")[0] in static}
        if not graph_roots - {"name"}:
            return None
        # Avoid a schema socket round trip for simple static requests. A name
        # absent from the graph declaration is a possible Live column, not a
        # reason to pull the entire socket table into the model.
        aliases = set(re.findall(r"\bAS\s+([A-Za-z_][A-Za-z0-9_]*)", projected, re.I))
        candidates = tokens - static.keys() - aliases - {"AS", "asc", "desc", "count", "sum", "avg", "min", "max"}
        candidates = {token for token in candidates if "." not in token}
        if not candidates:
            return None
        scope_filter = next((value for key, value in request.headers if key == "Filter"
                             and re.fullmatch(r"name\s*=\s*[A-Za-z0-9_.:-]+", value)), None)
        suffix = "\nFilter: " + scope_filter if scope_filter else ""
        static_query = "GET hosts\nColumns: " + " ".join(sorted(graph_roots | {"name"})) + suffix
        try:
            live_fields = candidates & await self._live_host_fields()
        except ValueError as exc:
            partial = await self._read("cache", Request("hosts", static_query, "snapshot", ()), scope)
            problem = issue("checkmk", "source_failed", str(exc), stage="discover")
            if partial.get("error"):
                return self._failure(problem, issue("cache", "source_failed", str(partial["error"])),
                                     attempted=["checkmk", "cache"])
            return {**partial, "schema": "nerdush-infrastructure-query/v1",
                    "issues": [problem], "source_attempts": ["checkmk", "cache"],
                    "availability": "present" if partial.get("rows") else "unknown",
                    "query_complete": False}
        if not live_fields:
            return None
        live_query = "GET hosts\nColumns: " + " ".join(sorted(live_fields | {"name"})) + suffix
        attempts, issues, results = [], [], []
        planned = {"cache": static_query, "checkmk": live_query}
        for name in self.priority:
            if name not in planned:
                continue
            text = planned[name]
            attempts.append(name)
            child = Request("hosts", text, "auto", ())
            result = self._full(await self._read(name, child, scope), scope)
            if result.get("error"):
                issues.append(issue(name, "source_failed", str(result["error"])))
            else:
                issues.extend(self._source_issues(name, result.get("issues", [])))
                results.append(result)
        if not results:
            return self._failure(*issues, attempted=attempts)
        combined = (self._combine(results, issues=issues) if len(results) > 1
                    else dict(results[0]))
        combined["query_complete"] = bool(
            len(results) == 2 and all(item.get("query_complete") for item in results) and not issues
        )
        combined["issues"] = issues
        combined["source_attempts"] = attempts
        combined["availability"] = "present" if combined.get("rows") else "unknown"
        try:
            intermediate = self.graph.retain_report(
                combined, scope=scope,
                replace_refs=tuple(item["result_ref"] for item in results if item.get("result_ref")),
            )
        except QueryError as exc:
            return self._failure(*issues, issue("query", "result_limit", str(exc), stage="retain"),
                                 attempted=attempts)
        final = await self.graph.query(
            {"operation": "result", "result_ref": intermediate["result_ref"],
             "query": request.query.replace("GET hosts", "GET result", 1)},
            scope=scope, static_enabled=True, live_enabled=True,
        )
        if final.get("error"):
            return {**intermediate, "schema": "nerdush-infrastructure-query/v1",
                    "issues": [*issues, issue("query", "partial_result", str(final["error"]), stage="calculate")],
                    "query_complete": False, "source_attempts": attempts,
                    "availability": combined["availability"]}
        return {**final, "schema": "nerdush-infrastructure-query/v1",
                "source_attempts": attempts, "issues": issues,
                "availability": "present" if final.get("total_rows", len(final.get("rows", [])))
                else "absent" if final.get("query_complete") and not issues else "unknown",
                "query_complete": bool(final.get("query_complete") and not issues)}

    def _full(self, result: dict, scope: str) -> dict:
        reference = result.get("result_ref")
        if reference:
            try:
                return self.graph.result(reference, scope=scope)
            except (ValueError, QueryError):
                pass
        return result

    @staticmethod
    def _projected_columns(request: Request) -> tuple[str, ...]:
        raw = next((value for name, value in request.headers if name == "Columns"), "")
        if not raw:
            return ()
        labels = []
        for clause in raw.split(","):
            alias = re.search(r"\s+AS\s+([A-Za-z_][A-Za-z0-9_]*)\Z", clause, re.I)
            if alias:
                labels.append(alias[1])
            else:
                # Compound expressions remain the native executor's contract.
                labels.extend(item for item in clause.split() if re.fullmatch(r"[\w.]+", item))
        return tuple(labels)

    @staticmethod
    def _has_gap(rows: list[dict], columns: tuple[str, ...]) -> bool:
        return bool(rows and columns and any(row.get(key) is None for row in rows for key in columns))

    @staticmethod
    def _combine(results: list[dict], *, issues: list[dict]) -> dict:
        """Merge only uniquely named rows, preserving every source's lineage."""
        primary = results[0]
        rows: list[dict] = []
        lineage: list[list[tuple[int, int]]] = []
        cell_sources: list[dict[str, tuple[int, int]]] = []
        by_name: dict[str, int] = {}
        ambiguous: set[str] = set()
        for source_index, source in enumerate(results):
            for row_index, row in enumerate(source.get("rows", [])):
                name = row.get("name")
                if not isinstance(name, str) or not name or name in ambiguous:
                    rows.append(dict(row))
                    lineage.append([(source_index, row_index)])
                    cell_sources.append({key: (source_index, row_index) for key in row})
                    continue
                if name not in by_name:
                    by_name[name] = len(rows)
                    rows.append(dict(row))
                    lineage.append([(source_index, row_index)])
                    cell_sources.append({key: (source_index, row_index) for key in row})
                    continue
                index = by_name[name]
                if any(member[0] == source_index for member in lineage[index]):
                    ambiguous.add(name)
                    rows.append(dict(row))
                    lineage.append([(source_index, row_index)])
                    cell_sources.append({key: (source_index, row_index) for key in row})
                    continue
                for key, value in row.items():
                    if rows[index].get(key) is None and value is not None:
                        rows[index][key] = value
                        cell_sources[index][key] = (source_index, row_index)
                lineage[index].append((source_index, row_index))
        combined = {
            **primary, "rows": rows, "row_count": len(rows),
            "query_complete": all(item.get("query_complete") is True for item in results) and not ambiguous,
            "source": "infrastructure",
            "source_dependencies": sorted({item.get("source", "topology") for item in results}),
            "issues": issues,
        }
        combined.pop("result_ref", None)
        combined.pop("observations", None)
        normalized_inputs = [normalize_result(item) for item in results]
        composed = compose_observations(combined, normalized_inputs, lineage)
        contract = composed.get("observations", {})
        source_contracts = [item.get("observations", {}) for item in normalized_inputs]
        for index, origins in enumerate(cell_sources):
            override = contract.get("row_overrides", {}).get(str(index), {})
            cells = override.setdefault("cells", {})
            for key, (source_index, source_row) in origins.items():
                source_contract = source_contracts[source_index]
                refs = (source_contract.get("row_overrides", {}).get(str(source_row), {})
                        .get("evidence_ids") or source_contract.get("default_evidence_ids", []))
                cells.setdefault(key, {})["evidence_ids"] = refs
        return composed

    async def _read(self, name: str, request: Request, scope: str) -> dict:
        if name == "cache":
            return await self.graph.query({"query": request.query}, scope=scope,
                                          static_enabled=True, live_enabled=self.enabled("checkmk"))
        result = await self.live.query(request.query)
        if result.get("error"):
            return result
        result = normalize_result(result, self.graph.observation_policy)
        try:
            return self.graph.retain_report(result, scope=scope)
        except QueryError as exc:
            return {"error": str(exc), "source": "livestatus", "query_complete": False}

    async def _problems(self, request: Request, *, scope: str) -> dict:
        if request.freshness == "snapshot":
            return self._failure(issue("query", "live_required", "Problems require a live source", stage="plan"))
        if not self.enabled("checkmk"):
            return self._failure(issue("checkmk", "source_disabled", "Check_MK is disabled", stage="plan"))
        options = dict(request.headers)
        if len(options) != len(request.headers) or set(options) - _PROBLEM_HEADERS:
            return self._failure(issue("query", "invalid_problem_headers", "Use Severity, Actionable and Host", stage="parse"))
        severity = options.get("Severity", "all")
        actionable = options.get("Actionable", "false")
        if severity not in {"all", "critical"} or actionable not in {"true", "false"}:
            return self._failure(issue("query", "invalid_problem_filter", "Invalid Severity or Actionable value", stage="parse"))
        result = await read_problems(self.repository, severity=severity,
                                     actionable=actionable == "true", host=options.get("Host"))
        if result.get("error"):
            source = str(result.get("source") or "checkmk")
            return self._failure(issue(source, "unresolved_identity" if source == "identity"
                                       else "source_failed", str(result["error"]),
                                       stage="resolve" if source == "identity" else "fetch"),
                                 attempted=[source])
        normalized = normalize_result(result, self.graph.observation_policy)
        normalized["schema"] = "nerdush-infrastructure-query/v1"
        normalized["source_attempts"] = ["checkmk"]
        normalized["availability"] = "present" if result.get("rows") else "absent" if result.get("query_complete") else "unknown"
        return self.graph.retain_report(normalized, scope=scope)

    @staticmethod
    def _source_issues(source: str, values: list) -> list[dict]:
        return [
            {
                **issue(str(value.get("source") or source),
                        str(value.get("code") or ("source_failed" if value.get("error") else "source_issue")),
                        str(value.get("error") or value.get("message") or "source_issue"),
                        stage=str(value.get("stage") or "fetch")),
                **{key: val for key, val in value.items()
                   if key not in {"source", "code", "message", "error", "stage"}},
            }
            for value in values if isinstance(value, dict)
        ]

    @staticmethod
    def _failure(*issues: dict, attempted: list[str] | None = None) -> dict:
        return {"schema": "nerdush-infrastructure-query/v1", "rows": [], "issues": list(issues),
                "source_attempts": attempted or [], "query_complete": False, "availability": "unknown"}
