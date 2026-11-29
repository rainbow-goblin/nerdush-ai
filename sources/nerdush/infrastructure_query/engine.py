"""Execute logical infrastructure queries through one configured source registry.

Models, compiled NLP actions and commands share this service. Sources supply
captured rows through private adapter projections. The public Cypher boundary
owns graph selection and computation. Presentation reads materialized results only.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace

from nerdush.agent.progress import progress_operation
from nerdush.observations.adapters import compose_observations, normalize_result
from nerdush.topology2.query_common import OwnerContext, QueryError
from nerdush.topology2.query_language import select_rows
from nerdush.topology2.query_results import restore

from .adapters import GraphAdapter, LiveAdapter
from .monitoring import REFRESH_METADATA, read_problems, refresh_native_context, refresh_problems
from .planning import capability_paths, native_safe, parse, plan, unified_schema
from .results import cell_freshness, get_path, merge_sources, nest_fields, set_path


def issue(source: str, code: str, message: str, *, stage: str = "fetch", **details) -> dict:
    """Carry the exact source failure and its stage across every consumer."""
    return {"source": source, "code": code, "message": message, "stage": stage, **details}


class InfrastructureQueryService:
    """Own acquisition, computation and completeness for every infrastructure call."""

    def __init__(self, graph, live, repository, *, priority, enabled: Callable[[str], bool],
                 standard, settings, declaration=None, adapters=(), presentation=None, external_network=None):
        """Inject configured standards and installed adapters without hidden defaults."""
        self.graph, self.live, self.repository = graph, live, repository
        self.standard, self.settings, self.declaration = standard, settings, declaration
        self.protocol = settings.protocol
        self.presentation = presentation
        self.external_network = external_network
        self.priority = tuple(dict.fromkeys("cache" if name == "redis" else name for name in priority))
        self.enabled = enabled
        self.adapters = {}
        self.register(GraphAdapter(graph))
        if live is not None:
            self.register(LiveAdapter(live, self.protocol, timezone=settings.timezone))
        for adapter in adapters:
            self.register(adapter)

    def register(self, adapter) -> None:
        """Only installed Python adapters grant a source an executable capability."""
        if adapter.name in self.adapters:
            raise ValueError(f"duplicate_source_adapter: {adapter.name}")
        self.adapters[adapter.name] = adapter

    def _logical_fields(self, collection: str) -> dict:
        """Reuse existing YAML response declarations even if a provider is down."""
        description = self.protocol.get("logical_collections", {}).get(collection, {})
        aliases = self.protocol["type_aliases"]
        fields = {}
        for kind in description.get("field_kinds", []):
            for name, declaration in self.graph.schema.kinds.get(kind, {}).get("fields", {}).items():
                fields[name] = {**declaration, "type": aliases.get(declaration["type"], declaration["type"])}
        return fields

    def result(self, reference: str, *, scope: str) -> dict:
        """Expose saved results without acquiring data or evaluating another query."""
        return self.graph.result(reference, scope=scope)

    async def resolve_identity(self, selector, *, kind=None, namespace=None, scope=None, resident=None) -> dict:
        """Resolve declared entities; unqualified legacy callers retain Host targets."""
        if kind is not None or namespace is not None or scope is not None or resident is not None:
            return await self.repository.resolve_entity_identity(selector, kind=kind,
                namespace=namespace, scope=scope, resident=resident)
        return await self.repository.resolve_host_identity(selector)

    async def query(self, query: str, *, scope: str, parameters=None, freshness=None) -> dict:
        """Expose Cypher only; adapter/native transport syntax stays private."""
        from .cypher import execute
        return await execute(self, query, parameters=parameters, freshness=freshness, scope=scope)

    async def _query_legacy(self, query: str, *, scope: str, retain_result: bool = True,
                            source_names: tuple[str, ...] | None = None,
                            refresh_observations: bool = True) -> dict:
        """Bound the entire source plan and return the same standard on every path."""
        try:
            request = parse(query, self.graph.limits.max_query_bytes, self.protocol,
                            self.standard.defaults["request"]["freshness"])
            self.standard.request_model.model_validate({"path": request.path, "query": request.query,
                                                        "freshness": request.freshness,
                                                        "headers": request.headers})
            async with asyncio.timeout(self.graph.limits.timeout_seconds):
                if request.path == "schema":
                    return await self._schema(request)
                if request.path == "result":
                    return await self._retained(request, scope)
                if request.path == "problems":
                    return await self._problems(request, scope)
                return await self._selection(request, scope, retain_result=retain_result,
                    source_names=source_names, refresh_observations=refresh_observations)
        except (QueryError, ValueError, TypeError, KeyError) as exc:
            return self._failure(issue("query", "invalid_query", str(exc), stage="plan"))
        except TimeoutError:
            return self._failure(issue("query", "query_timeout", "Infrastructure query deadline exceeded"))

    def _failure(self, *issues, attempts=()) -> dict:
        """A failure or unqueried source never establishes absence."""
        return self.standard.normalize_result({
            "rows": [], "issues": list(issues), "source_attempts": list(attempts),
            "query_complete": False, "execution_status": "failed", "availability": "unknown",
            "coverage": {"objects": "unknown", "fields": "unknown", "predicates": "unknown"}})

    async def _schema(self, request) -> dict:
        """Describe real registered capabilities without attaching the whole catalogue to prompts."""
        sources = [{"name": name, "registered": name in self.adapters, "enabled": self.enabled(name)}
                   for name in self.priority]
        catalog = self.graph.schema.document()
        attempts, problems, empty_dynamic_sources = [], [], []
        if request.schema_scope:
            target = request.schema_scope
            if target == "presentation" or target.startswith("presentation."):
                catalog = getattr(self.presentation, "profile_catalog", None)
                if catalog is None:
                    raise QueryError("presentation_profiles_unavailable")
                catalog = catalog.describe(target.partition(".")[2])
                # The model selected this profile. Return its declared query
                # context in the same discovery read; do not interpret a question.
                linked = catalog.get('query_guides', [])
                guides = getattr(self.declaration, 'query_guides', {})
                if set(linked) - set(guides):
                    raise QueryError('unknown_profile_query_guide:' + ','.join(sorted(set(linked) - set(guides))))
                if linked:
                    catalog['query_guides'] = {name: guides[name] for name in linked}
            elif target == "problems":
                catalog = {"collection": target, "fields_by_source": {"checkmk": self.protocol["problem_fields"]}}
            elif target in self.graph.schema.kinds:
                catalog = self.graph.schema.document([target])
            else:
                fields = {}
                for name in self.priority:
                    adapter = self.adapters.get(name)
                    if adapter is None or not adapter.supports(target):
                        continue
                    if not self.enabled(name) and not adapter.requires_target:
                        continue
                    try:
                        attempts.append(name)
                        declared = await adapter.describe(target)
                        # The graph adapter describes all nested descendants for query
                        # planning. A schema lookup needs the direct record fields;
                        # deeper branches can be requested by their declared type.
                        if name == "cache" and target.split(".")[0] in self.graph.schema.roots:
                            kind, _ = self.graph.schema.traversal(target.split("."))
                            declared = self.graph.schema.kinds[kind]["fields"]
                        if not declared:
                            missing = issue(name, "collection_fields_unavailable",
                                f"No declared fields returned for collection {target}",
                                stage="discover", collection=target)
                            # A dynamically probed native table may not belong to
                            # this provider at all. It cannot invalidate a schema
                            # declared by another installed collector.
                            if hasattr(adapter, 'capability') and target not in getattr(adapter, 'collections', {}):
                                empty_dynamic_sources.append(missing)
                            else:
                                problems.append(missing)
                            continue
                        fields[name] = declared
                    except (ValueError, OSError, QueryError) as exc:
                        problems.append(issue(name, "schema_discovery_failed", str(exc), stage="discover"))
                if not fields:
                    problems.extend(empty_dynamic_sources)
                    if not problems:
                        problems.append(issue("query", "unknown_collection", target, stage="discover"))
                    return self._failure(*problems, attempts=attempts)
                catalog = {"collection": target, "fields_by_source": fields,
                           "not_applicable_sources": [item['source'] for item in empty_dynamic_sources]}
                catalog["logical_fields"] = self._logical_fields(target)
        catalog["collector_collections"] = sorted({collection for adapter in self.adapters.values()
            for collection in getattr(adapter, "collections", {})})
        complete = not problems
        return self.standard.normalize_result({"catalog": catalog, "sources": sources,
            "query_language": self.protocol["version"], "operations": self.protocol["headers"],
            "rows": [], "issues": problems, "source_attempts": attempts, "availability": "present",
            "query_complete": complete, "execution_status": "complete" if complete else "partial",
            "coverage": {"objects": "complete", "fields": "complete" if complete else "partial",
                         "predicates": "complete", "scope": "schema"}})

    async def _retained(self, request, scope: str) -> dict:
        """Evaluate complete saved inputs, preserving source observation times."""
        payload = {"operation": "result", "result_ref": request.result_ref, "query": request.query}
        if request.combine:
            payload["combine"] = request.combine
        result = await self.graph.query(payload, scope=scope, static_enabled=True, live_enabled=True)
        if result.get("error"):
            return self._failure(issue("retained", "query_failed", str(result["error"]), stage="calculate"), attempts=["retained"])
        result["source_attempts"] = ["retained"]
        return self.standard.normalize_result(result)

    async def _problems(self, request, scope: str) -> dict:
        """Preserve the existing source-side HARD/actionable monitoring query."""
        if request.time_range or request.freshness == "snapshot":
            return self._failure(issue("query", "invalid_problem_request", "Problems require a current monitoring source", stage="plan"))
        if self.live is None or not self.enabled("checkmk"):
            return self._failure(issue("checkmk", "source_disabled", "Monitoring source is disabled", stage="plan"))
        defaults = self.standard.defaults["problems"]
        result = await read_problems(self.repository, severity=request.options.get("Severity", defaults["severity"]),
            actionable=(request.options["Actionable"] == "true" if "Actionable" in request.options else defaults["actionable"]),
            host=request.host)
        if result.get("error"):
            return self._failure(issue(result.get("source", "checkmk"), "source_failed", str(result["error"])), attempts=["checkmk"])
        if getattr(self.graph.observation_policy, 'refresh_stale_live', False):
            result = await refresh_problems(self, result, scope=scope)
        result.setdefault("source_attempts", ["checkmk"])
        result["availability"] = "present" if result["rows"] else "absent" if result.get("query_complete") else "unknown"
        result["coverage"] = {"objects": "complete" if result.get("query_complete") else "partial",
                              "fields": "complete", "predicates": "complete", "scope": "monitoring_problems"}
        if request.headers:
            schema, kind = unified_schema(self.graph.schema, request.path, [self.protocol["problem_fields"]])
            compiled = plan(request.query, schema, kind, self.graph.limits)
            result = normalize_result(result, self.graph.observation_policy)
            rows = restore(result["rows"], compiled.budget)
            owners = [OwnerContext({"name": row.get("host_name")}, index, record=row)
                      for index, row in enumerate(rows)]
            selected = select_rows(list(zip(rows, owners, strict=True)), request.query.splitlines()[1:],
                                   compiled.schema, compiled.kind, compiled.budget,
                                   plan=compiled.compiled, include_lineage=True)
            lineage = selected.pop("_row_lineage")
            selected = compose_observations(selected, [result], [[(0, index) for index in indices] for indices in lineage])
            detail = selected.pop("coverage")
            missing = [name for name, counts in {**detail.get("matched_fields", {}), **detail.get("statistics", {})}.items()
                       if counts.get("unknown", 0)]
            objects = result["query_complete"]
            predicates = detail["unknown_filters"] == 0
            complete = objects and predicates and not missing
            selected.update(source="infrastructure", source_attempts=result.get("source_attempts", ["checkmk"]),
                issues=result.get("issues", []),
                query_complete=complete, execution_status=result.get("execution_status", "complete"),
                availability="present" if selected["rows"] else "absent" if objects and predicates else "unknown",
                coverage={"objects": "complete" if objects else "partial", "fields": "partial" if missing else "complete",
                          "predicates": "complete" if predicates else "partial", "missing_fields": missing,
                          "field_counts": detail.get("fields", {}), "matched_field_counts": detail.get("matched_fields", {}),
                          "scope": "monitoring_problems", "details": detail})
            selected.update({key: result[key] for key in ('source_dependencies',
                                                         *REFRESH_METADATA) if key in result})
            result = selected
        return self._retain(result, scope)

    async def _targets(self, request) -> tuple[list[dict], list[dict]]:
        """Recognize only explicit finite identity constraints for remote collectors."""
        selectors = []
        if request.host:
            selectors.append(request.host)
        else:
            # Only a pure OR of exact names is a finite source constraint. Mixed
            # logical filters are evaluated locally and never trigger a fleet scan.
            headers = request.headers
            filters = [value for name, value in headers if name == "Filter"]
            logical = [(name, value) for name, value in headers if name in {"And", "Or", "Negate"}]
            finite = bool(filters) and (not logical and len(filters) == 1 or logical == [("Or", str(len(filters)))])
            if finite:
                for value in filters:
                    parts = value.split(None, 2)
                    if len(parts) != 3 or parts[:2] not in (["name", "="], ["host.name", "="]):
                        selectors = []
                        break
                    literal = parts[2]
                    if literal.startswith('"'):
                        literal = json.loads(literal)
                    if not isinstance(literal, str):
                        selectors = []
                        break
                    selectors.append(literal)
        if len(selectors) > self.settings.max_targeted_hosts:
            return [], [issue("query", "target_limit", "Explicit remote target count exceeds configured bound", stage="resolve")]
        identities, issues = [], []
        for selector in dict.fromkeys(selectors):
            resolved = await self.resolve_identity(selector)
            if resolved.get("status") != "verified":
                issues.append(issue("identity", "unresolved_identity", str(selector), stage="resolve", resolution=resolved))
            else:
                identities.append({**resolved, "requested_selector": selector})
        return identities, issues

    @staticmethod
    def _canonical_request(request, identities):
        """Apply verified alias resolution to finite exact host predicates."""
        names = {identity["requested_selector"]: identity["canonical_name"] for identity in identities}
        headers = []
        for name, value in request.headers:
            parts = value.split(None, 2)
            if name == "Filter" and len(parts) == 3 and parts[:2] in (["name", "="], ["host.name", "="]):
                literal = json.loads(parts[2]) if parts[2].startswith('"') else parts[2]
                if literal in names:
                    value = f"{parts[0]} = {json.dumps(names[literal])}"
            headers.append((name, value))
        return replace(request, headers=tuple(headers), query="\n".join([
            f"GET {request.path}", *(f"{name}: {value}" for name, value in headers)]))

    async def _needed_fields(self, inputs, fields, identity_fields, collection):
        """Refresh only missing or stale cells after combining earlier providers."""
        if not inputs:
            return fields, fields
        keys = await self._keys(inputs, identity_fields, collection, [])
        merged = merge_sources(inputs, keys, [])
        rows = merged["rows"]
        missing = tuple(field for field in fields if not rows or any(get_path(row, field) is None for row in rows))
        refresh = tuple(field for field in fields if field in missing or any(
            cell_freshness(merged, index, field) in {"stale", "unknown"}
            for index in range(len(rows))))
        return missing, refresh

    async def _selection(self, request, scope: str, *, retain_result: bool = True,
                         source_names: tuple[str, ...] | None = None,
                         refresh_observations: bool = True) -> dict:
        """Collect capable field projections, merge identities, then execute one plan."""
        identities, issues = await self._targets(request)
        if request.host and issues:
            return self._failure(*issues)
        request = self._canonical_request(request, identities)
        candidates, descriptions, attempts = [], {}, []
        for name in self.priority:
            if source_names is not None and name not in source_names:
                continue
            adapter = self.adapters.get(name)
            if adapter is None or not adapter.supports(request.path):
                continue
            if request.freshness == "snapshot" and name != "cache" or request.freshness == "live" and name == "cache":
                continue
            try:
                if self.enabled(name) or adapter.requires_target or name == "cache":
                    description = await adapter.describe(request.path)
                    if description:
                        descriptions[name] = description
                        candidates.append(adapter)
            except (ValueError, OSError, QueryError) as exc:
                issues.append(issue(name, "schema_discovery_failed", str(exc), stage="discover"))
        if not candidates:
            return self._failure(*issues, issue("query", "no_supported_source", request.path, stage="plan"))
        logical_fields = self._logical_fields(request.path)
        schema, kind = unified_schema(self.graph.schema, request.path, [*descriptions.values(), logical_fields])
        compiled = plan(request.query, schema, kind, self.graph.limits)
        unprovided = tuple(field for field in capability_paths(logical_fields, compiled.dependencies)
                           if not any(field in capability_paths(description, compiled.dependencies)
                                      for description in descriptions.values()))
        if unprovided:
            provider = self.protocol["logical_collections"][request.path]["source"]
            issues.append(issue(provider, "source_unavailable", "Declared fields have no available provider",
                                stage="plan", fields=list(unprovided)))
        policy = self.protocol.get("collections", {}).get(request.path)
        if policy is None and request.path.split(".")[0] in self.graph.schema.roots:
            policy = self.protocol["graph_collections"]
        if policy is None:
            policy = self.protocol["other_collections"]
        identity_fields = tuple(policy["identity_fields"])
        population = policy["population"]
        native_fields = capability_paths(descriptions.get('checkmk', {}), compiled.dependencies)
        refresh_native = (refresh_observations and getattr(self.graph.observation_policy, 'refresh_stale_live', False)
            and request.freshness != 'snapshot'
            and request.path in self.protocol['source_capabilities']['checkmk']['observation_fields']
            and bool(set(native_fields) - set(identity_fields)))
        # Delegate exact native queries when one source owns the selection, so
        # thousands of services can be counted without pulling them into Python.
        active = [adapter for adapter in candidates if self.enabled(adapter.name)]
        if (not refresh_native and len(active) == 1 and active[0].name == "checkmk"
                and native_safe(request, descriptions["checkmk"], self.protocol)):
            result = await self.live.query(request.query)
            if result.get("error"):
                return self._failure(issue("checkmk", "source_failed", str(result["error"])), attempts=["checkmk"])
            result["source_attempts"] = ["checkmk"]
            result["availability"] = "present" if result.get("rows") else "absent" if result.get("query_complete") else "unknown"
            return self._retain(result, scope, retain=retain_result)
        inputs, contexts, source_refs, input_adapters = [], [], [], []
        for adapter in candidates:
            acquisition_freshness = request.freshness
            fields = capability_paths(descriptions[adapter.name], compiled.dependencies)
            identity_projection = capability_paths(descriptions[adapter.name], identity_fields)
            if not fields and compiled.dependencies and not (population == "union" and not adapter.requires_target):
                continue
            missing, refresh = fields, fields
            if adapter.requires_target and request.freshness == "auto":
                missing, refresh = await self._needed_fields(inputs, fields, identity_fields, request.path)
                fields = refresh if self.enabled(adapter.name) and identities else missing
                if not fields:
                    continue
                # A stale/missing measurement selected for collection must not
                # be satisfied from the backend's longer-lived cache again.
                if refresh:
                    acquisition_freshness = 'live'
            if not self.enabled(adapter.name):
                if fields:
                    issues.append(issue(adapter.name, "source_disabled", "Source is disabled by configuration", stage="plan", fields=list(fields)))
                continue
            if adapter.requires_target and not identities:
                if fields:
                    issues.append(issue(adapter.name, "explicit_target_required", "Remote acquisition requires a resolved finite host selection", stage="plan", fields=list(fields)))
                continue
            if len(attempts) >= self.settings.max_source_reads:
                issues.append(issue(adapter.name, "source_read_limit", "Configured source read budget reached", stage="plan"))
                break
            attempts.append(adapter.name)
            projection = tuple(dict.fromkeys((*fields, *identity_projection)))
            with progress_operation("collecting_evidence", source=adapter.name, operation=request.path):
                try:
                    result = await adapter.read(request.path, projection, identities=identities or None,
                        filters=(), time_range=request.time_range, freshness=acquisition_freshness, scope=scope,
                        **({'options': request.options} if request.options else {}))
                except (OSError, ValueError, QueryError) as exc:
                    issues.append(issue(adapter.name, "source_failed", str(exc), error=str(exc)))
                    continue
            if result.get("error"):
                issues.append(issue(adapter.name, "source_failed", str(result["error"]), error=str(result["error"])))
                continue
            contexts.append(result.pop("_contexts", []))
            inputs.append(normalize_result(result, self.graph.observation_policy))
            input_adapters.append(adapter)
            if result.get("result_ref"):
                source_refs.append(result["result_ref"])
            issues.extend(result.get("issues", []))
        if not inputs:
            return self._failure(*issues, attempts=attempts)
        resolved_keys = await self._keys(inputs, identity_fields, request.path, issues)
        merged = merge_sources(inputs, resolved_keys, issues)
        lineage = merged.pop("_input_lineage")
        rows = restore(merged["rows"], compiled.budget)
        owners = []
        for index, (row, members) in enumerate(zip(rows, lineage, strict=True)):
            contextual = next((contexts[source][position] for source, position in members
                               if source < len(contexts) and position < len(contexts[source])), None)
            owners.append(replace(contextual, key=index, record=row,
                                  host=row.get("host", contextual.host)) if contextual else
                          OwnerContext(row if kind == "Host" else row.get("host"), index, record=row))
        with progress_operation("topology_query", source="infrastructure", operation="calculate"):
            selected = select_rows(list(zip(rows, owners, strict=True)), request.query.splitlines()[1:],
                                   compiled.schema, compiled.kind, compiled.budget,
                                   plan=compiled.compiled, include_lineage=True)
        selected_lineage = selected.pop("_row_lineage")
        selected = compose_observations(selected, [merged], [[(0, i) for i in indices] for indices in selected_lineage])
        detail = selected.pop("coverage")
        # Host collectors enrich existing identities; their field failures do
        # not imply undiscovered hosts. Child collections can add objects.
        domain_sources = {adapter.name for adapter in candidates
                          if self.enabled(adapter.name) and (not adapter.requires_target or request.path != "hosts")}
        domain_inputs = [item for item, adapter in zip(inputs, input_adapters, strict=True)
                         if adapter.name in domain_sources]
        if not domain_sources and identities and request.path == "hosts":
            domain_sources = {adapter.name for adapter in input_adapters}
            domain_inputs = inputs
        object_complete = bool(domain_inputs) and all(item.get("query_complete") is True for item in domain_inputs) and not any(
            entry.get("code") in {"source_failed", "schema_discovery_failed", "source_read_limit", "ambiguous_identity", "unresolved_identity"}
            and (entry.get("source") in domain_sources or entry.get("stage") in {"merge", "resolve"})
            for entry in issues)
        missing_fields = [name for name, counts in {**detail.get("matched_fields", {}), **detail.get("statistics", {})}.items()
                          if counts.get("unknown", 0)]
        conflicting_fields = sorted({entry["path"] for entry in issues if entry.get("code") == "conflicting_observations"
                                     and entry.get("path") in compiled.dependencies})
        field_complete = not missing_fields and not conflicting_fields
        predicate_complete = detail.get("unknown_filters", 0) == 0
        execution_complete = object_complete and field_complete and predicate_complete
        selected.update(source="infrastructure", issues=issues, source_attempts=attempts,
            source_dependencies=merged.get("source_dependencies", []),
            query_complete=execution_complete,
            execution_status="partial" if any(entry.get("code") in {
                "source_failed", "schema_discovery_failed", "source_read_limit", "source_disabled"
            } for entry in issues) else "complete",
            availability="present" if selected["rows"] else "absent" if object_complete and predicate_complete else "unknown",
            coverage={"objects": "complete" if object_complete else "partial",
                      "fields": "complete" if field_complete else "partial",
                      "predicates": "complete" if predicate_complete else "partial",
                      "missing_fields": missing_fields,
                      "conflicting_fields": conflicting_fields,
                      "field_counts": detail.get("fields", {}),
                      "matched_field_counts": detail.get("matched_fields", {}),
                      "scope": {"collection": request.path, "sources": attempts,
                                "hosts": [identity["canonical_name"] for identity in identities]},
                      "details": detail})
        for column, path in selected.get('column_paths', {}).items():
            declaration = next((description[path] for description in descriptions.values()
                                if path in description), None)
            if declaration:
                selected.setdefault('column_semantics', {})[column] = {
                    'field': path.rsplit('.',1)[-1], 'source_backed':True,
                    **({'unit':declaration['unit']} if declaration.get('unit') else {})}
        if any(item.get('time_window') for item in inputs):
            selected['source_windows'] = [item['time_window'] for item in inputs if item.get('time_window')]
        if refresh_native:
            for source, (item, adapter) in enumerate(zip(inputs, input_adapters, strict=True)):
                if adapter.name != 'checkmk':
                    continue
                # Filters, ordering and limits can discard stale measurements.
                # Acquire context for the complete native input scope before an
                # empty/current-looking selection can hide those dependencies.
                indices = list(range(len(item['rows'])))
                if not indices:
                    continue
                subset = {key: value for key, value in item.items() if key not in {
                    'observations', 'rows', 'result_ref', 'result_handle', 'preview', 'total_rows'}}
                subset['rows'] = [item['rows'][index] for index in indices]
                subset = compose_observations(subset, [item], [[(0, index)] for index in indices])
                selected.update(await refresh_native_context(self, subset, collection=request.path, scope=scope))
        return self._retain(selected, scope, replace_refs=tuple(source_refs), retain=retain_result)

    async def _keys(self, inputs: list[dict], fields: tuple[str, ...], collection: str, issues: list) -> dict:
        """Canonicalize host identity while retaining exact child/service keys."""
        keys, resolved = {}, {}
        for source_index, source in enumerate(inputs):
            for row_index, raw in enumerate(source.get("rows", [])):
                row = nest_fields(raw)
                values = [get_path(row, field) for field in fields]
                if not values or any(value is None for value in values):
                    keys[(source_index, row_index)] = None
                    continue
                selector = values[0]
                if isinstance(selector, str) and (collection == "hosts" or fields[0] in {"host.name", "host_name"}):
                    if selector not in resolved:
                        resolved[selector] = await self.resolve_identity(selector)
                    identity = resolved[selector]
                    if identity.get("status") != "verified":
                        keys[(source_index, row_index)] = None
                        issues.append(issue(source.get("source", "identity"), "unresolved_identity", selector,
                                            stage="merge", resolution=identity))
                        continue
                    values[0] = identity.get("asset_id") or identity.get("asset") or identity["canonical_name"]
                    # Name is a logical identity here; retain the source alias
                    # in metadata while selections use the verified canonical name.
                    if selector != identity["canonical_name"]:
                        source.setdefault("identity_resolutions", []).append({"row": row_index, "path": fields[0],
                            "original": selector, "canonical_name": identity["canonical_name"]})
                        if fields[0] in raw:
                            raw[fields[0]] = identity["canonical_name"]
                        else:
                            set_path(raw, fields[0], identity["canonical_name"])
                if any(not isinstance(value, (str, int, float, bool)) for value in values):
                    keys[(source_index, row_index)] = None
                    issues.append(issue(source.get("source", "identity"), "invalid_identity_key", str(values), stage="merge"))
                    continue
                keys[(source_index, row_index)] = tuple(values)
        return keys

    def _retain(self, result: dict, scope: str, *, replace_refs=(), retain=True) -> dict:
        """Store exact full rows, then adapt only the bounded model preview."""
        normalized = normalize_result(result, self.graph.observation_policy)
        result = self.standard.normalize_result(normalized)
        result.pop("preview", None)
        if not retain:
            self.graph.discard_results(replace_refs, scope=scope)
            return result
        preview = self.graph.retain_report(result, scope=scope, replace_refs=replace_refs)
        preview.pop("preview", None)
        return self.standard.normalize_result(preview)

    async def finalize_answer(self, draft, *, scope: str):
        """Execute declared saved-result views; presentation receives only materialized data."""
        draft = self.standard.normalize_answer(draft.model_dump() if hasattr(draft, "model_dump") else draft)
        from .grouping import materialize_groupings
        draft = await materialize_groupings(self, draft, scope=scope)
        for diagnostic in list(draft.diagnostics):
            if diagnostic.code != "legacy_query" or not isinstance(diagnostic.value, str):
                continue
            refs = draft.presentation.result_refs
            if len(refs) != 1:
                continue
            query = diagnostic.value
            if not query.startswith("GET result"):
                continue
            transformed = await self._query_legacy(query + "\nResultRef: " + refs[0], scope=scope)
            if transformed.get("result_ref"):
                previous = refs[0]
                draft.presentation.result_refs = [transformed["result_ref"]]
                for fact in draft.content.facts:
                    if fact.result_ref == previous:
                        fact.result_ref = transformed["result_ref"]
                diagnostic.code = "legacy_query_applied"
            else:
                for problem in transformed.get("issues", []):
                    draft.content.caveats.append(problem["message"])
        from nerdush.presentation.profiles import validate_profile_selections
        validate_profile_selections(draft, self, getattr(self.presentation, "profile_catalog", None),
                                    self.standard.models["Column"], scope=scope, require_layout=True)
        return draft


