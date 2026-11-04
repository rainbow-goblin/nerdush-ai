"""Bounded, scope-isolated result lifecycle for direct topology queries."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from nerdush.agent.progress import progress_operation
from nerdush.observations.adapters import normalize_result, preview_observations
from nerdush.observations.facts import with_selection_facts

from .query_language import QueryError, execute
from .query_results import execute_result
from .query_schema import QuerySchema
from .repository import Topology2Repository, Topology2Unavailable

logger = logging.getLogger(__name__)


def shape(value, allowed, required):
    if set(value) - allowed or required - set(value):
        raise QueryError("invalid_request_fields")


class GraphQueryService:
    """Own bounded, scope-isolated cursors for exact materialized query results."""

    def __init__(self, repository: Topology2Repository, limits: Any, *, observations=None) -> None:
        self.repository, self.limits = repository, limits
        self.observation_policy = observations
        self.schema = QuerySchema(repository.reader.catalogue)
        self.cursors: OrderedDict[str, tuple[float, str, list[dict], dict]] = (
            OrderedDict()
        )
        self.results: OrderedDict[str, tuple[float, str, dict]] = OrderedDict()
        self.active_scopes: set[str] = set()
        self.pending_results: dict[str, int] = {}
        self.inherited_results: dict[str, dict[str, dict]] = {}
        self.inherited_primary: dict[str, list[str]] = {}
        self.inherited_presentation: dict[str, dict] = {}

    def begin_scope(self, scope: str, *, inherited: dict | None = None,
                    primary_refs: list[str] | None = None, presentation: dict | None = None) -> None:
        """Retain this bounded turn's results through slow model calls."""
        self.active_scopes.add(scope)
        if inherited:
            self.inherited_results[scope] = {ref: {**result, "selection_reuse": {"kind": "session"}}
                                              for ref, result in inherited.items()}
            self.inherited_primary[scope] = primary_refs or list(inherited)
            self.inherited_presentation[scope] = deepcopy(presentation or {})

    def result(self, reference: str, *, scope: str) -> dict:
        """Read a materialized selection for presentation, never recollect Live."""
        entry = self.results.get(reference)
        inherited = self.inherited_results.get(scope, {})
        primary = self.inherited_primary.get(scope, list(inherited))
        if reference == "previous" and len(primary) == 1 and primary[0] in inherited:
            return inherited[primary[0]]
        if reference in inherited:
            return inherited[reference]
        # Accept only an exact handle advertised by a retained result, never
        # fuzzy repair or prefix matching of a model-transcribed UUID.
        aliases = [item[2] for item in self.results.values()
                   if item[1] == scope and (scope in self.active_scopes or time.monotonic() < item[0])
                   and item[2].get('result_handle') == reference]
        aliases.extend(value for value in inherited.values()
                       if reference in {value.get('result_handle'), value.get('result_ref')})
        unique = {value.get('result_ref'): value for value in aliases}
        if len(unique) == 1:
            return next(iter(unique.values()))
        if (
            entry is None
            or entry[1] != scope
            or (scope not in self.active_scopes and time.monotonic() >= entry[0])
        ):
            raise QueryError("result_expired_or_unknown")
        return entry[2]

    def previous_context(self, scope: str) -> dict:
        """Describe only the final results inherited by this session's active turn."""
        from nerdush.memory.selections import selection_context
        return selection_context({"results": self.inherited_results.get(scope, {}),
                                  "primary_refs": self.inherited_primary.get(scope, []),
                                  "presentation": self.inherited_presentation.get(scope, {})})

    async def final_view(self, references: list[str], *, scope: str, query: str | None = None,
                         merge: bool = False, protected_refs: tuple[str, ...] = ()) -> str | None:
        """Materialize a final local projection, freeing only unselected turn intermediates."""
        inputs = [self.result(reference, scope=scope) for reference in dict.fromkeys(references)]
        if not inputs or (len(inputs) > 1 and not merge):
            if query:
                raise QueryError("final_view_requires_one_selection_or_compatible_comparison")
            return None
        if len(inputs) > 1 and any(set(inputs[0].get("columns", [])) != set(item.get("columns", []))
                                   for item in inputs[1:]):
            if query:
                raise QueryError("final_view_requires_compatible_columns")
            return None
        active_turn = scope in self.active_scopes
        source = inputs[0]
        for item in inputs[1:]:
            source = await asyncio.to_thread(execute_result, {
                "query": "GET result", "combine": {"how": "union", "result_ref": "right"}},
                [source, item], self.limits)
        if query:
            source = await asyncio.to_thread(execute_result, {"query": query}, [source], self.limits)
        if len(inputs) == 1 and not query:
            return inputs[0].get("result_ref", references[0])
        if active_turn and scope not in self.active_scopes:
            raise QueryError("request_scope_closed")
        source["source_dependencies"] = sorted({dependency for item in inputs
            for dependency in item.get("source_dependencies", [item.get("source")]) if dependency})
        # The terminal declaration has selected its inputs; discarded discovery
        # results no longer need a retention slot and cannot become attachments.
        discarded = tuple(key for key, entry in self.results.items()
                          if entry[1] == scope and key not in protected_refs)
        return self.retain_report(source, scope=scope, replace_refs=discarded)["result_ref"]

    def retention_count(self, scope: str) -> int:
        """Active requests have independent result budgets, including pending work."""
        return (sum(entry[1] == scope for entry in self.results.values()) + self.pending_results.get(scope, 0)
                if scope in self.active_scopes else len(self.results) + sum(self.pending_results.values()))

    def retain_report(self, result: dict, *, scope: str, replace_refs: tuple[str, ...] = ()) -> dict:
        """Retain filtered source evidence under the same bounded presentation lifecycle."""
        result = with_selection_facts(normalize_result(result, self.observation_policy))
        if len(result.get("rows", [])) > self.limits.max_rows:
            raise QueryError("result_row_limit")
        if len(json.dumps(result, ensure_ascii=False).encode()) > self.limits.max_result_bytes:
            raise QueryError("result_bytes_limit")
        for key, entry in list(self.results.items()):
            if entry[1] not in self.active_scopes and time.monotonic() >= entry[0]:
                del self.results[key]
        discarded = {key for key in replace_refs if key in self.results and self.results[key][1] == scope}
        if self.retention_count(scope) - len(discarded) >= self.limits.max_retained_results:
            raise QueryError("result_retention_limit")
        self.discard_results(discarded, scope=scope)
        reference = "topology2:" + uuid4().hex
        retained = {**result, "result_ref": reference, 'result_handle': 'r:' + reference.split(':', 1)[1][:12]}
        self.results[reference] = (time.monotonic() + self.limits.cursor_ttl_seconds, scope, retained)
        return preview_observations({**retained, "rows": retained["rows"][:self.limits.page_size],
                "total_rows": len(retained["rows"]),
                "preview_complete": len(retained["rows"]) <= self.limits.page_size},
                0, min(len(retained["rows"]), self.limits.page_size))

    def discard_results(self, references, *, scope: str) -> None:
        """Release consumed private inputs without touching another request's data."""
        for reference in references:
            if reference in self.results and self.results[reference][1] == scope:
                del self.results[reference]

    def release(self, scope: str) -> None:
        """Drop all selections once the owning turn has been persisted."""
        self.active_scopes.discard(scope)
        self.inherited_results.pop(scope, None)
        self.inherited_primary.pop(scope, None)
        self.inherited_presentation.pop(scope, None)
        for registry in (self.results, self.cursors):
            for key, entry in list(registry.items()):
                if entry[1] == scope:
                    del registry[key]

    async def query(
        self,
        request: dict,
        *,
        scope: str,
        static_enabled: bool = True,
        live_enabled: bool = True,
    ) -> dict:
        """Route schema, query and continuation without implicit static refresh."""
        try:
            if not isinstance(request, dict):
                raise QueryError("request must be a JSON object")
            operation = request.get("operation", "query")
            if operation == "schema":
                shape(request, {"operation", "kinds"}, {"operation"})
                document = self.schema.document()
                if "kinds" in request:
                    if not isinstance(request["kinds"], list) or any(
                        kind not in document["kinds"] for kind in request["kinds"]
                    ):
                        raise QueryError("kinds must list declared type names")
                    document = {
                        **document,
                        "kinds": {
                            kind: document["kinds"][kind] for kind in request["kinds"]
                        },
                    }
                return document
            text = request.get("query", "")
            if operation == "query" and isinstance(text, str) and not text.lstrip().startswith("GET "):
                if not static_enabled:
                    raise QueryError("resident_source_disabled")
                shape(request, {"operation", "query", "parameters", "page_size"}, {"query"})
                from nerdush.infrastructure_query.cypher import execute_graph
                return await execute_graph(self, text, parameters=request.get("parameters"), scope=scope)
            if isinstance(text, str) and len(text.encode()) > self.limits.max_query_bytes:
                raise QueryError("query_bytes_limit")
            if isinstance(text, str) and re.fullmatch(r"GET schema(?: [A-Za-z_][A-Za-z0-9_]*(?: [A-Za-z_][A-Za-z0-9_]*)*)?", text.strip().split("\n")[0]):
                lines = text.strip().splitlines()
                if len(lines) != 1:
                    raise QueryError("schema_has_no_headers")
                kinds = lines[0].split()[2:]
                return self.schema.document(kinds or None)
            if operation == "result":
                return await self.query_result(request, scope=scope, static_enabled=static_enabled, live_enabled=live_enabled)
            if not static_enabled:
                return {
                    "error": "source_disabled",
                    "source": "cache",
                    "query_complete": False,
                }
            now = time.monotonic()
            for key, entry in list(self.cursors.items()):
                if now >= entry[0] and entry[1] not in self.active_scopes:
                    del self.cursors[key]
            for key, entry in list(self.results.items()):
                if now >= entry[0] and entry[1] not in self.active_scopes:
                    del self.results[key]
            if operation == "continue":
                shape(request, {"operation", "cursor"}, {"operation", "cursor"})
                token, separator, offset = str(request["cursor"]).partition(":")
                cursor = self.cursors.get(token)
                if cursor is None or cursor[1] != scope:
                    raise QueryError(
                        "cursor_expired_or_unknown: rerun the original query"
                    )
                _, _, pages, metadata = cursor
                if (
                    not separator
                    or not offset.isdecimal()
                    or not 0 < int(offset) < len(pages)
                ):
                    raise QueryError("invalid cursor page")
                index = int(offset)
                if metadata.get("live_provenance") and not live_enabled:
                    return {
                        "error": "source_disabled",
                        "source": "checkmk",
                        "query_complete": False,
                    }
                return self.page(token, pages, metadata, index)
            if operation != "query":
                raise QueryError("operation must be schema, query, result or continue")
            if (
                scope in self.active_scopes
                and (
                    sum(entry[1] == scope for entry in self.results.values())
                    + self.pending_results.get(scope, 0)
                )
                >= self.limits.max_retained_results
            ):
                raise QueryError(
                    "result_retention_limit: reuse the retained results; this turn cannot materialize another selection"
                )
            page_size = request.get("page_size")
            if page_size is None:
                page_size = self.limits.page_size
            if type(page_size) is not int or page_size < 1:
                raise QueryError("page_size must be a positive integer")
            # Page size is a delivery preference, not a query correctness constraint.
            # Cap an oversized preview without forcing the model to repeat a query.
            page_size = min(page_size, self.limits.page_size)
            resident = self.repository.capture()
            active_turn = scope in self.active_scopes
            self.pending_results[scope] = self.pending_results.get(scope, 0) + 1
            try:
                shape(request, {"operation", "query", "page_size"}, {"query"})
                if not isinstance(request["query"], str):
                    raise QueryError("query must be an LQL string")
                execution = {}
                with progress_operation("topology_query", source="topology", generation=resident.generation):
                    result = await asyncio.to_thread(execute, resident.snapshot, request["query"], self.schema, self.limits,
                                                     metrics=execution)
                logger.info("TOPOLOGY2 query execution generation=%s index_build_id=%s path=%s access=%s scope_rows=%s candidate_rows=%s matched=%s predicate_evaluations=%s indexes=%s elapsed_s=%s",
                            resident.generation, execution.get("index_build_id"), request["query"].splitlines()[0], execution.get("access"),
                            execution.get("scope_rows"), execution.get("candidate_rows"), execution.get("matched"),
                            execution.get("predicate_evaluations"), execution.get("indexed_fields"), execution.get("elapsed_s"))
                if "rows" not in result:
                    return result
            finally:
                remaining = self.pending_results[scope] - 1
                if remaining:
                    self.pending_results[scope] = remaining
                else:
                    del self.pending_results[scope]
            if active_turn and scope not in self.active_scopes:
                raise QueryError("request_scope_closed")
            result.update(
                generation=resident.generation,
                collected_at=resident.collected_at,
                row_count=len(result["rows"]),
            )
            try:
                age = max(
                    0.0,
                    (
                        datetime.now(UTC)
                        - datetime.fromisoformat(resident.collected_at)
                    ).total_seconds(),
                )
            except (ValueError, TypeError):
                # An opaque publish marker does not prove freshness.
                age = None
            result["static_cache"] = {
                "observed_at": resident.collected_at,
                "age_seconds": round(age, 3) if age is not None else None,
                "ttl_seconds": self.limits.static_ttl_seconds,
                "stale": None if age is None else bool(self.limits.static_ttl_seconds and age >= self.limits.static_ttl_seconds),
            }
            inventory_cells = result.pop("_inventory_cells", {})
            result = normalize_result(result, self.observation_policy)
            if inventory_cells:
                from .enrichment_provenance import attach
                result = attach(result, self.observation_policy, inventory_cells)
            result = with_selection_facts(result)
            encoded = json.dumps(
                result, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            )
            if len(encoded.encode("utf-8")) > self.limits.max_result_bytes:
                raise QueryError(
                    "result_size_limit: select narrower fields/branches; no data was silently truncated"
                )
            rows = result.pop("rows")
            pages: list[dict] = []
            batch: list[dict] = []
            size = 0
            for index, row in enumerate(rows):
                text = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                if len(text) > self.limits.page_chars:
                    if batch:
                        pages.append({"rows": batch})
                        batch, size = [], 0
                    for offset in range(0, len(text), self.limits.page_chars):
                        pages.append(
                            {
                                "rows": [],
                                "row_fragment": {
                                    "row": index,
                                    "offset": offset,
                                    "total_chars": len(text),
                                    "json_text": text[
                                        offset : offset + self.limits.page_chars
                                    ],
                                },
                            }
                        )
                else:
                    if batch and (
                        len(batch) >= page_size
                        or size + len(text) > self.limits.page_chars
                    ):
                        pages.append({"rows": batch})
                        batch, size = [], 0
                    batch.append(row)
                    size += len(text)
            if batch or not pages:
                pages.append({"rows": batch})
            token = uuid4().hex
            result_ref = f"topology2:{token}"
            result["result_ref"] = result_ref
            while len(self.results) >= self.limits.max_retained_results:
                expired = next(
                    (
                        key
                        for key, entry in self.results.items()
                        if entry[1] not in self.active_scopes
                    ),
                    None,
                )
                if expired is None:
                    # Active turns are bounded by the application's request semaphore;
                    # never evict another turn's still-needed selection.
                    break
                del self.results[expired]
                self.cursors.pop(expired.removeprefix("topology2:"), None)
            self.results[result_ref] = (
                time.monotonic() + self.limits.cursor_ttl_seconds,
                scope,
                {**result, "rows": rows},
            )
            if len(pages) > 1:
                self.cursors[token] = (
                    time.monotonic() + self.limits.cursor_ttl_seconds,
                    scope,
                    pages,
                    result,
                )
            return self.page(token, pages, result, 0)
        except (QueryError, Topology2Unavailable) as exc:
            return {
                "error": str(exc),
                "query_complete": False,
                "delivery_complete": True,
                "rows": [],
            }
        except (TypeError, KeyError, RecursionError, ValueError, ArithmeticError) as exc:
            return {
                "error": f"invalid_request: {exc}",
                "query_complete": False,
                "delivery_complete": True,
                "rows": [],
            }

    async def query_result(self, request, *, scope, static_enabled, live_enabled):
        """Apply local LQL to complete retained rows without recapturing topology or Live."""
        shape(request, {"operation", "query", "result_ref", "combine", "page_size"},
              {"operation", "query", "result_ref"})
        if not isinstance(request["query"], str) or not isinstance(request["result_ref"], str):
            raise QueryError("result_query_requires_query_and_reference")
        inputs = [self.result(request["result_ref"], scope=scope)]
        if request.get("combine") is not None:
            combination = request["combine"]
            if not isinstance(combination, dict) or not isinstance(combination.get("result_ref"), str):
                raise QueryError("invalid_result_combination")
            inputs.append(self.result(combination["result_ref"], scope=scope))
        for result in inputs:
            dependencies = result.get("source_dependencies", [result.get("source")])
            if not static_enabled and "topology" in dependencies:
                raise QueryError("source_disabled: cache")
            if not live_enabled and ("livestatus" in dependencies or result.get("live_provenance")):
                raise QueryError("source_disabled: checkmk")
        page_size = request.get("page_size", self.limits.page_size)
        if type(page_size) is not int or page_size < 1:
            raise QueryError("page_size must be a positive integer")
        active_turn = scope in self.active_scopes
        if self.retention_count(scope) >= self.limits.max_retained_results:
            raise QueryError("result_retention_limit")
        self.pending_results[scope] = self.pending_results.get(scope, 0) + 1
        try:
            with progress_operation("topology_query", source="retained"):
                result = await asyncio.to_thread(execute_result, request, inputs, self.limits)
        finally:
            remaining = self.pending_results[scope] - 1
            if remaining:
                self.pending_results[scope] = remaining
            else:
                del self.pending_results[scope]
        if active_turn and scope not in self.active_scopes:
            raise QueryError("request_scope_closed")
        result["source_dependencies"] = sorted({source for original in inputs
            for source in original.get("source_dependencies", [original.get("source")]) if source})
        delivered = self.retain_report(result, scope=scope)
        delivered["rows"] = delivered["rows"][:min(page_size, self.limits.page_size)]
        delivered["preview_complete"] = len(delivered["rows"]) == delivered["total_rows"]
        return preview_observations(delivered, 0, len(delivered["rows"]))

    def page(self, token: str, pages: list[dict], metadata: dict, index: int) -> dict:
        """Advance a cursor, placing the presentation contract before bulky diagnostics."""
        next_index = index + 1
        more = next_index < len(pages)
        priority = (
            "result_ref",
            "row_count",
            "summaries",
            "query_complete",
            "coverage",
            "generation",
            "collected_at",
            "static_cache",
            "live_cache",
        )
        result = {
            key: metadata[key]
            for key in priority
            if key in metadata
        }
        result.update(pages[index])
        result.update(
            (key, value)
            for key, value in metadata.items()
            if key not in result
        )
        result.update({
            "page": index + 1,
            "pages": len(pages),
            "delivery_complete": not more,
            "next_cursor": f"{token}:{next_index}" if more else None,
        })
        start = sum(len(page.get("rows", [])) for page in pages[:index]) + len({
            page["row_fragment"]["row"] for page in pages[:index] if "row_fragment" in page})
        return preview_observations(result, start, len(result.get("rows", [])))

