"""Public Cypher boundary, source procedures and observation-preserving results.

Resident MATCH queries pin one generation and never implicitly union external
monitoring objects into Host. Source acquisition is explicit in CALL procedures;
their private adapter projections use the existing native transport compiler.
"""
from __future__ import annotations

import asyncio
import json
import re
from copy import deepcopy
from dataclasses import fields, is_dataclass, replace
from types import SimpleNamespace

from nerdush.observations.adapters import assess_groups, normalize_result
from nerdush.observations.lineage import inherited_evidence, selected_evidence
from nerdush.topology2.cypher_graph import GraphSchema, GraphView, Node
from nerdush.topology2.cypher_parser import Query, parse, walk
from nerdush.topology2.cypher_runtime import Executor, Frame, Validator, expressions_in
from nerdush.topology2.enrichment_provenance import attach
from nerdush.topology2.query_common import QueryError, WorkBudget
from nerdush.topology2.query_results import restore, row_schema
from nerdush.topology2.repository import Topology2Unavailable

from .adapters import nested_row
from .monitoring import REFRESH_METADATA, refresh_dependencies
from .planning import Request
from .procedures import PROCEDURES, ROW, outputs
from .procedures import document as procedure_document


def clauses(query):
    """Visit nested pipeline clauses so each source call is acquired exactly once."""
    for branch in query.branches:
        for clause in branch:
            yield clause
            if clause.kind == "subquery":
                yield from clauses(clause.data)
            # EXISTS is pure graph execution: source I/O is never hidden in it.
            for operand in expressions_in(Query(((clause,),))):
                for expression in walk(operand):
                    if expression.op == "exists":
                        nested = list(clauses(expression.value))
                        if any(item.kind == "call" for item in nested):
                            raise QueryError("source_CALL_not_allowed_in_EXISTS")
                        yield from nested


def options_map(value, allowed):
    """Reject misspelled acquisition directives rather than silently ignoring them."""
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise QueryError(f"invalid_procedure_options: allowed={sorted(allowed)}")
    return value


def catalog(service, schema, kind=None):
    """Generate the public language contract from the executable declaration."""
    kinds = [kind] if isinstance(kind, str) else kind
    if kinds is not None:
        if not isinstance(kinds, list) or not kinds or any(not isinstance(k, str) for k in kinds):
            raise QueryError("schema_type_requires_string_or_nonempty_list")
        for label in kinds:
            schema.label(label)
    result = schema.document(kinds)
    result["query_language"] = "cypher"
    result["relationships"] = {name: [{"start": start, "path": list(path), "end": end}
        for start, path, end in entries if not kinds or start in kinds or end in kinds]
        for name, entries in schema.relationships.items()
        if not kinds or any(start in kinds or end in kinds for start, _, end in entries)}
    result["procedures"] = procedure_document()
    declaration = service.graph.schema.declaration
    result["entity_identity"] = {path: rule for path, rule in getattr(declaration, "identity", {}).get("entities", {}).items()
                                 if not kinds or service.graph.schema.root_kind(path.split(".")) in kinds}
    result["entity_reference_function"] = "infra.entityRef(node)"
    result["collector_collections"] = sorted({name for adapter in service.adapters.values()
        for name in getattr(adapter, "collections", {})})
    result["logical_collections"] = sorted(service.protocol.get("logical_collections", {}))
    return result


class CypherRequest:
    """Prepare, validate, execute and retain one read-only source/graph pipeline."""

    def __init__(self, service, query, parameters, freshness, scope):
        """Only explicitly supplied parameters bind Cypher's $parameter syntax."""
        if not isinstance(parameters, dict) or any(not isinstance(key, str) for key in parameters):
            raise QueryError("parameters_require_string_keyed_map")
        if freshness not in {"auto", "snapshot", "live"}:
            raise QueryError("invalid_freshness")
        self.service, self.parameters, self.freshness, self.scope = service, parameters, freshness, scope
        self.budget = WorkBudget(service.graph.limits)
        self.parsed_query = parse(query, service.graph.limits)
        self.query = self.parsed_query
        self.uses_resident = any(clause.kind in {"match", "optional"} for clause in clauses(self.query))
        self.schema = GraphSchema(service.graph.schema)
        # The source procedures can also operate before topology publication.
        try:
            self.resident = service.repository.capture()
        except Topology2Unavailable:
            self.resident = None
        snapshot = self.resident.snapshot if self.resident else {}
        self.query = self.bind_identities(self.query, snapshot)
        self.view = GraphView(snapshot, self.schema, self.budget)
        self.inputs, self.prepared, self.descriptors = [], {}, {}
        self.native_source_attempts = ()
        self.catalog_result = None
        self.stage = "plan"

    def bind_identities(self, query, snapshot):
        """Bind exact Host locators through the resident index, preserving query scope.

        Only identity comparisons are transformed. Arbitrary string literals,
        MonitoringTarget selections and shared input parameters remain untouched.
        """
        from nerdush.topology2.cypher_graph import SEMANTIC_LABEL_FIELDS
        from nerdush.topology2.cypher_parser import Expr, NodePattern, Query
        identity_labels = {"Host", *SEMANTIC_LABEL_FIELDS}
        identity_fields = {"name", "host", "asset", "local_host", "remote_host", "guest", "hypervisor", "root", "dependent"}
        labels = {}
        for clause in clauses(query):
            if clause.kind in {"match", "optional"}:
                for pattern in clause.data[0]:
                    for node in pattern.nodes:
                        labels[node.name] = set(node.labels)

        def locator(expression, field):
            if expression.op == "parameter":
                value = self.parameters.get(expression.value)
            elif expression.op == "literal":
                value = expression.value
            elif expression.op == "list":
                return replace(expression, args=tuple(locator(item, field) for item in expression.args))
            else:
                return expression
            if isinstance(value, list):
                return Expr("list", tuple(locator(Expr("literal", value=item), field) for item in value))
            if not isinstance(value, str):
                return expression
            normalized = value.casefold().rstrip(".")
            from nerdush.topology2.dns_enrichment import reference_is_current
            assets = {asset for asset in getattr(snapshot, "by_reference", {}).get(normalized, ())
                      if reference_is_current(snapshot.hosts[asset], normalized)}
            if len(assets) > 1:
                raise QueryError("host_identity_ambiguous")
            if len(assets) != 1:
                return expression
            asset = next(iter(assets))
            host = snapshot.hosts.get(asset)
            return Expr("literal", value=asset if field == "asset" else host.name) if host else expression

        def transform(value):
            if isinstance(value, Query) and value is not query:
                return self.bind_identities(value, snapshot)
            if isinstance(value, Expr) and value.op == "binary" and value.value in {"=", "IN"}:
                left, right = value.args
                for field_expr, literal_expr, reverse in ((left, right, False), (right, left, True)):
                    if field_expr.op == "property" and field_expr.value in identity_fields:
                        base = field_expr.args[0]
                        if (base.op == "variable" and labels.get(base.value, set()).intersection(identity_labels)
                                and (field_expr.value != "name" or "Host" in labels.get(base.value, set()))):
                            bound = locator(literal_expr, field_expr.value)
                            return replace(value, args=(bound, field_expr) if reverse else (field_expr, bound))
            if isinstance(value, NodePattern) and set(value.labels).intersection(identity_labels):
                return replace(value, properties=tuple((key, locator(expr, key) if key in identity_fields
                                                        and (key != "name" or "Host" in value.labels) else expr)
                                                      for key, expr in value.properties))
            if is_dataclass(value):
                return replace(value, **{field.name: transform(getattr(value, field.name)) for field in fields(value)})
            if isinstance(value, tuple):
                return tuple(transform(item) for item in value)
            return value

        return transform(query)

    def arguments(self, expressions):
        """Acquisition arguments are constant or parameter-based, never per-row I/O."""
        for expression in expressions:
            if any(node.op in {"variable", "property", "aggregate", "exists"} for node in walk(expression)):
                raise QueryError("procedure_arguments_require_constants_or_parameters")
            Validator(self.schema, self.parameters, {}).expression(expression)
        executor = Executor(self.view, self.parameters)
        return [executor.evaluate(expr, Frame()) for expr in expressions]

    async def acquire(self, name, args, *, source_filters=()):
        """Call configured acquisition methods with validated, narrow projections."""
        service = self.service
        signature = PROCEDURES.get(name)
        if signature is None:
            raise QueryError(f"unknown_procedure: {name}")
        if not signature["min_arguments"] <= len(args) <= signature["max_arguments"]:
            raise QueryError(f"invalid_procedure_arity: {name}; arguments={signature['arguments']}")
        if name in {'infrastructure.capabilities', 'infrastructure.functions', 'infrastructure.guide'}:
            from .capabilities import document, function_catalog
            if len(args) > (1 if name == 'infrastructure.guide' else 0):
                raise QueryError('invalid_procedure_arity')
            detail = document(service, self.schema)
            if name == 'infrastructure.functions':
                detail = {'functions': function_catalog()}
                detail['reference'] = ('infrastructure.guide("query_grammar"), '
                    'infrastructure.guide("time_and_quantities") and infrastructure.guide("entity_identity")')
            if name == 'infrastructure.guide':
                guides = getattr(service.declaration, 'query_guides', {})
                if args and (not isinstance(args[0], str) or args[0] not in guides):
                    raise QueryError('unknown_guide_topic: ' + ', '.join(sorted(guides)))
                detail = {'topic': args[0], 'text': guides[args[0]]} if args else {'topics': sorted(guides)}
            self.catalog_result = detail
            return {'rows':[{'catalog':detail}], 'columns':['catalog'], 'query_complete':True,
                    'coverage':{'objects':'complete','fields':'complete','predicates':'complete'}}
        if name == "infrastructure.metricSchema":
            if args:
                raise QueryError("invalid_procedure_arity")
            from .metric_catalog import document
            self.catalog_result = document()
            return {"rows": [{"catalog": self.catalog_result}], "columns": ["catalog"], "query_complete": True}
        if name in {"infrastructure.ipRegistration", "infrastructure.networkProbe"}:
            diagnostics = getattr(service, "external_network", None)
            if self.freshness == "snapshot" or diagnostics is None:
                raise QueryError("external_network_source_unavailable")
            if name == "infrastructure.ipRegistration":
                return await diagnostics.registration(args[0], freshness=self.freshness)
            options = options_map(args[2] if len(args) == 3 else {}, signature["options"])
            return await diagnostics.probe(args[0], args[1], options, freshness=self.freshness)
        if name == "infrastructure.metrics":
            from .metrics import read_metrics
            if not 1 <= len(args) <= 2:
                raise QueryError("invalid_procedure_arity")
            options = options_map(args[1] if len(args) == 2 else {}, PROCEDURES[name]["options"])
            freshness = options.get("freshness", self.freshness)
            if freshness not in {"auto", "snapshot", "live"}:
                raise QueryError("invalid_freshness")
            return await read_metrics(service, args[0], hosts=options.get("hosts"), freshness=freshness, scope=self.scope,
                                      result_refs=options.get("result_refs"))
        if name in {"topology.schema", "topology.catalog"}:
            if len(args) > (1 if name == "topology.schema" else 0):
                raise QueryError("invalid_procedure_arity")
            detail = catalog(service, self.schema, args[0] if args else None)
            self.catalog_result = detail
            return {"rows": [{"catalog": detail}], "columns": ["catalog"], "query_complete": True,
                    "coverage": {"objects": "complete", "fields": "complete", "predicates": "complete"}}
        if name == "topology.result":
            if not 1 <= len(args) <= 2 or not isinstance(args[0], str):
                raise QueryError("topology.result_requires_reference")
            options = options_map(args[1] if len(args) == 2 else {}, PROCEDURES[name]["options"])
            if any(type(value) is not bool for value in options.values()):
                raise QueryError("invalid_result_view_options")
            result = service.result(args[0], scope=self.scope)
            if options.get('metadata'):
                if options.get('record_view') or options.get('details'):
                    raise QueryError('metadata_view_cannot_select_record_or_group_details')
                # The original envelope is still immutable and scope-bound.
                # Project only requested metadata, with the same Cypher engine.
                metadata = {key: value for key, value in result.items()
                            if key not in {'rows', 'group_details', 'summaries'}}
                return {'rows': [{'metadata': metadata}], 'columns': ['metadata'],
                        'source_result_ref': args[0], 'query_complete': True,
                        'execution_status': 'complete', 'availability': 'present',
                        'coverage': {'objects': 'complete', 'fields': 'complete', 'predicates': 'complete'}}
            if options.get("details"):
                result = result.get("group_details", {}).get("source")
                if result is None:
                    raise QueryError("result_has_no_group_details")
            if options.get("record_view"):
                from nerdush.presentation.records import record_result
                result = record_result(result)
            elif options.get("details"):
                result = dict(result)
                result.pop("result_ref", None)
            if options.get("record_view") or options.get("details"):
                result["source_result_ref"] = args[0]
            return result
        if name == "infrastructure.schema":
            if len(args) != 1 or not isinstance(args[0], str):
                raise QueryError("infrastructure.schema_requires_collection")
            result = await service._schema(Request("schema", "GET schema", (), "snapshot", schema_scope=args[0]))
            self.catalog_result = result.get("catalog")
            return {**result, "rows": [{"catalog": result["catalog"]}] if "catalog" in result else [], "columns": ["catalog"]}
        if name == "infrastructure.problems":
            if len(args) > 1:
                raise QueryError("invalid_procedure_arity")
            options = options_map(args[0] if args else {}, PROCEDURES[name]["options"])
            severity = options.get("severity", service.standard.defaults["problems"]["severity"])
            actionable = options.get("actionable", service.standard.defaults["problems"]["actionable"])
            if severity not in {"all", "warning", "critical"} or type(actionable) is not bool:
                raise QueryError("invalid_problem_options")
            host = options.get("host")
            self.target(host)
            return await service._problems(Request("problems", "GET problems", (), self.freshness,
                host=host, options={"Severity": severity, "Actionable": str(actionable).lower()}), self.scope)
        if name != "infrastructure.collection":
            raise QueryError(f"unknown_procedure: {name}")
        if not 1 <= len(args) <= 2 or not isinstance(args[0], str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", args[0]):
            raise QueryError("infrastructure.collection_requires_collection")
        collection = args[0]
        options = options_map(args[1] if len(args) == 2 else {}, PROCEDURES[name]["options"])
        freshness = options.get("freshness", self.freshness)
        if freshness not in {"auto", "snapshot", "live"}:
            raise QueryError("invalid_freshness")
        host, time_range = options.get("host"), options.get("time_range")
        self.target(host)
        if time_range is not None and not isinstance(time_range, str):
            raise QueryError("time_range_requires_string: use 'today' or a positive integer followed by m, h or d, e.g. '6h'")
        self.target(time_range)
        hosts = options.get('hosts')
        if hosts is not None:
            if host is not None or not isinstance(hosts, list) or not hosts:
                raise QueryError('hosts_requires_nonempty_list_without_host')
            for target in hosts:
                self.target(target)
                if not target:
                    raise QueryError('hosts_requires_nonempty_target')
            hosts = list(dict.fromkeys(hosts))
        fields = options.get("columns")
        if fields is None:
            declared = await service._schema(Request("schema", "GET schema", (), freshness, schema_scope=collection))
            if "catalog" not in declared:
                return declared
            fields = list(dict.fromkeys(field for fields_by_source in declared["catalog"].get("fields_by_source", {}).values()
                                        for field in fields_by_source))
        if not isinstance(fields, list) or not fields or any(not isinstance(field, str) or
                not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", field) for field in fields):
            raise QueryError("columns_require_declared_field_path_list")
        lines = [f"GET {collection}", "Columns: " + ", ".join(fields), f"Freshness: {freshness}"]
        native = service.adapters.get('checkmk')
        non_null = set(native.capability.get('predicate_pushdown', {}).get('non_nullable_fields', {}).get(collection, [])) if native else set()
        if (freshness=='live' and non_null and all(field in non_null for field in fields)
                and not set(options).intersection({'host','hosts','selector','table','time_range'})):
            # Use the same native acquisition path with optimization on or off.
            # Otherwise the local source merger may canonicalize raw identifiers
            # or add unrelated host-resolution diagnostics before WHERE.
            lines[1] = 'Columns: ' + ' '.join(fields)
        if time_range:
            lines.append("TimeRange: " + time_range)
        for option in ('selector','table'):
            if option in options:
                value = options[option]
                if isinstance(value, dict) and option == 'selector':
                    import json
                    value = json.dumps(value, sort_keys=True)
                self.target(value)
                if value:
                    lines.append(option.title() + ': ' + value)
        lines.extend(f'{header}: {value}' for header, value in source_filters)
        inputs = []
        targets = hosts if hosts is not None else [host]
        target_resolutions = {}
        if hosts is not None:
            targets = []
            for selector in hosts:
                self.budget.check()
                identity = await service.resolve_identity(selector)
                target_resolutions[selector] = {'status': identity.get('status','unknown'),
                    'canonical_name': identity.get('canonical_name')}
                if identity.get('status') == 'verified':
                    if identity['canonical_name'] not in targets:
                        targets.append(identity['canonical_name'])
                else:
                    from .engine import issue
                    inputs.append(service._failure(issue('identity','unresolved_identity',selector,
                        stage='resolve',resolution=identity)))
            if len(targets) > service.settings.max_targeted_hosts:
                raise QueryError('max_targeted_hosts_exceeded')
        for target in targets:
            result = await service._query_legacy('\n'.join([*lines, *(['Host: '+target] if target else [])]), scope=self.scope)
            if result.get('result_ref'):
                result = service.result(result['result_ref'], scope=self.scope)
            inputs.append(result)
        result = inputs[0]
        if len(inputs) > 1:
            from nerdush.observations.adapters import compose_observations
            template = next((item for item in inputs if item.get('rows') or item.get('columns')), inputs[0])
            result = {**template, 'rows': [row for item in inputs for row in item.get('rows', [])],
                'source_backed': any(item.get('source_backed', item.get('source_attempts')) for item in inputs),
                'issues': [issue for item in inputs for issue in item.get('issues',[])],
                'query_complete': all(item.get('query_complete') for item in inputs),
                'execution_status': 'partial' if any(item.get('execution_status')!='complete' for item in inputs) else 'complete',
                'selection_limited': any(item.get('selection_limited') for item in inputs),
                'source_attempts': list(dict.fromkeys(s for item in inputs for s in item.get('source_attempts',[]))),
                'coverage': {dim: 'complete' if all(item.get('coverage',{}).get(dim)=='complete' for item in inputs) else 'partial'
                             for dim in ('objects','fields','predicates')}}
            result.pop('result_ref', None)
            result.pop('observations', None)
            result['source_dependencies'] = [{key: item[key] for key in
                ('source','generation','source_dependencies','result_ref','collected_at','observed_at') if key in item}
                for item in inputs]
            generations = {generation for item in inputs for entry in [item,*item.get('source_dependencies',[])]
                           if isinstance(entry,dict)
                           for generation in ([entry['generation']] if entry.get('generation') else entry.get('generations',[]))}
            if len(generations)>1:
                result.pop('generation',None)
                result['generations'] = sorted(generations)
            if any(item.get('source_windows') for item in inputs):
                result['source_windows'] = [window for item in inputs for window in item.get('source_windows',[])]
            result = compose_observations(result, inputs,
                [[(i,j)] for i,item in enumerate(inputs) for j in range(len(item.get('rows',[])))])
        if source_filters:
            result['predicate_pushdown'] = {'source':'checkmk', 'headers':list(source_filters), 'local_recheck':True}
            result['source_result_ref'] = result.pop('result_ref',None)
        if target_resolutions:
            result['target_resolutions'] = target_resolutions
            result['source_result_ref'] = result.pop('result_ref',None)
        if not result.get('columns'):
            result['columns'] = fields
        return result

    @staticmethod
    def target(value):
        """Keep source framing separate from arbitrary Cypher strings/parameters."""
        if value is not None and (not isinstance(value, str) or any(ord(char) < 32 for char in value)):
            raise QueryError("invalid_source_target_or_time_range")

    def materialize(self, clause, result):
        """Wrap full saved rows with typed nested fields and original cell lineage."""
        if result.get("result_ref"):
            result = self.service.result(result["result_ref"], scope=self.scope)
        result = normalize_result(result, self.service.graph.observation_policy)
        index = len(self.inputs)
        self.inputs.append(result)
        rows = restore(result.get("rows", []), self.budget)
        from nerdush.topology2.retained_values import restore_graph_values
        restored = []
        for offset, row in enumerate(rows):
            references = {}
            for anchor in result.get("graph_entity_references", {}).get(str(offset), []):
                if (not isinstance(anchor, dict) or set(anchor) - {"path", "reference", "generation", "locators"}
                        or not {"path", "reference", "generation"}.issubset(anchor)
                        or not isinstance(anchor["path"], list)
                        or any(type(part) not in {str, int} for part in anchor["path"])):
                    raise QueryError("invalid_retained_entity_reference")
                path = tuple(anchor["path"])
                binding = (anchor["reference"], anchor["generation"])
                if path in references and references[path] != binding:
                    raise QueryError("ambiguous_retained_entity_reference")
                references[path] = binding
            restored.append(restore_graph_values(row, result.get("graph_value_schema", {}),
                            self.view, (index, offset), references=references))
        rows = restored
        columns = result.get("columns", [])
        if clause.data[0] == "infrastructure.collection":
            rows = [nested_row(row) for row in rows]
            # Preserve typed paths even for an unavailable provider/empty scope.
            root_columns = list(dict.fromkeys(field.split(".")[0] for field in columns))
        else:
            root_columns = columns
        label = f"ProcedureRow{len(self.prepared)}"
        # Query-local inferred fields receive defaults below. Keep those
        # additions separate from the immutable retained source metadata.
        source_semantics = deepcopy(result.get("column_semantics", {}))
        record_metadata = source_semantics
        if clause.data[0] == "infrastructure.collection":
            record_metadata = {}
            for column, metadata in source_semantics.items():
                target, parts = record_metadata, column.split('.')
                for part in parts[:-1]:
                    target = target.setdefault(part, {}).setdefault("record_fields", {})
                target[parts[-1]] = metadata
        inferred = row_schema(rows, root_columns, self.budget, prefix=label,
                              column_semantics=record_metadata)
        from nerdush.topology2.retained_values import bind_shape_types
        bind_shape_types(inferred.kinds, label, result.get("graph_value_schema", {}), self.schema.kinds)
        trusted = bool(result.get("source_backed", result.get("source_attempts")))
        for kind_spec in inferred.kinds.values():
            for field_name, field_spec in kind_spec['fields'].items():
                metadata = field_spec.setdefault('column_semantics', {})
                metadata.setdefault('source_backed', trusted)
                metadata.setdefault('field', field_name)
        for column, metadata in source_semantics.items():
            kind_spec = inferred.kinds[label]
            path = column.split('.') if clause.data[0]=='infrastructure.collection' else [column]
            spec = None
            for position, segment in enumerate(path):
                spec = kind_spec['fields'].get(segment)
                if spec is None:
                    break
                if position < len(path)-1:
                    kind_spec = inferred.kinds.get(spec['type'], {'fields':{}})
            if spec is not None:
                spec.update(column_semantics=metadata, unknown_values=metadata.get("unknown_values", []))
        self.schema.kinds.update({kind: spec for kind, spec in inferred.kinds.items() if kind != "Snapshot"})
        for column, spec in self.schema.kinds[label]["fields"].items():
            metadata = spec.setdefault("column_semantics", {})
            metadata.setdefault("source_backed", trusted)
            metadata.setdefault("field", column)
        self.descriptors[clause.data[0]] = outputs(label)
        self.prepared[id(clause)] = [{ROW: self.view.node(label, row, ("procedure", index, offset),
                                      offset, "", None, (index, offset))}
                                     for offset, row in enumerate(rows)]
        # A procedure name may appear with different result schemas in one query.
        # The validator uses per-clause descriptors, not the last invocation.
        self.descriptors[id(clause)] = outputs(label)

    def prepare_identity(self, clause):
        """Register a pure row procedure without executing it or acquiring sources."""
        name = clause.data[0]
        label = f"ProcedureRow{len(self.prepared)}"
        fields = {key: {"type": declared, "column_semantics": {
            "field": key, "source_backed": self.resident is not None}}
            for key, declared in PROCEDURES[name]["row_fields"].items()}
        self.schema.kinds[label] = {"fields": fields, "projection_record": True}
        self.descriptors[name] = self.descriptors[id(clause)] = outputs(label)
        cache = {}

        def resolve(args):
            """Evaluate against this request's generation, once per exact argument set."""
            self.budget.check()
            try:
                key = json.dumps(args, sort_keys=True, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError):
                key = None
            if key is not None and key in cache:
                return cache[key]
            options = options_map(args[1] if len(args) == 2 else {}, PROCEDURES[name]["options"])
            if self.resident is None:
                resolution = {"status": "unavailable", "error": "topology2_unavailable"}
            else:
                resolution = self.service.repository.resolve_entity_identity_in(self.resident, args[0],
                    kind=options.get("kind"), namespace=options.get("namespace"), scope=options.get("scope"))
            result = normalize_result({"rows": [resolution], "columns": list(resolution), "source": "topology",
                "query_complete": self.resident is not None, "source_backed": self.resident is not None,
                "source_attempts": ["resident"] if self.resident else [],
                "coverage": {dimension: "complete" if self.resident else "unknown"
                             for dimension in ("objects", "fields", "predicates")},
                "entity_references": {candidate["reference"]: self.resident.generation
                    for candidate in resolution.get("candidates", [])} if self.resident else {},
                "generation": self.resident.generation if self.resident else None},
                self.service.graph.observation_policy)
            index = len(self.inputs)
            self.inputs.append(result)
            rows = [{ROW: self.view.node(label, resolution, ("procedure", index, 0),
                                        0, "", None, (index, 0))}]
            if key is not None:
                cache[key] = rows
            self.budget.check()
            return rows

        self.prepared[id(clause)] = resolve

    async def refresh_native_domains(self, validator, output):
        """Use validated record dependencies for an explicit live native read.

        This uses the existing domain registry and atomic publication boundary.
        It never refreshes retained procedure rows or the host inventory merely
        because the request asks for live observations from one native domain.
        """
        if (self.freshness != "live" or not self.uses_resident
                or getattr(self.service, "resident_only", False)):
            return
        enricher = getattr(self.service.repository, "enricher", None)
        refresh = getattr(self.service.repository, "refresh_domains", None)
        if enricher is None or refresh is None:
            return
        from nerdush.topology2.query_schema import collection_type

        def record_kind(declared):
            declared = declared.removesuffix("?")
            collection = collection_type(declared)
            return collection[1] if collection else declared

        kinds = {record_kind(kind) for kind in validator.read_kinds}
        complete = [record_kind(kind) for kind in (*validator.record_reads,
            *(kind for name, kind in output.items() if name in validator.resident_variables))]
        expanded = set()
        while complete:
            kind = complete.pop()
            if kind in expanded:
                continue
            expanded.add(kind)
            definition = self.schema.kinds.get(kind, {})
            if not definition:
                continue
            kinds.add(kind)
            complete.extend(record_kind(spec["type"]) for spec in definition.get("fields", {}).values()
                            if not spec.get("runtime"))
        sources = {self.schema.kinds.get(kind, {}).get("source") for kind in kinds}
        selected = tuple(source for source, spec, _ in enricher.registry.phase("domain", enricher.settings)
                         if validator.unscoped_resident or source in sources
                         or self.schema.kinds["Snapshot"]["fields"][spec["root"]]["type"] in kinds)
        if not selected:
            return
        self.stage = "acquire"
        previous = self.resident
        self.resident = await refresh(sources=selected)
        self.budget.check()
        if previous is None or self.resident.generation != previous.generation:
            self.native_source_attempts = selected
        # Bind resident identities and all subsequent graph access to the same
        # refreshed generation. Prepared external rows keep their own origins.
        before = tuple(clauses(self.query))
        self.query = self.bind_identities(self.parsed_query, self.resident.snapshot)
        for old, new in zip(before, clauses(self.query)):
            if id(old) in self.prepared:
                self.prepared[id(new)] = self.prepared.pop(id(old))
            if id(old) in self.descriptors:
                self.descriptors[id(new)] = self.descriptors.pop(id(old))
        self.view = GraphView(self.resident.snapshot, self.schema, self.budget)

    async def run(self):
        """Validate all resident expressions before source reads, then validate rows."""
        called = [clause for clause in clauses(self.query) if clause.kind == "call"]
        if getattr(self.service, "resident_only", False) and any(clause.data[0].startswith("infrastructure.") for clause in called):
            raise QueryError("source_procedures_require_query_infrastructure")
        external_calls = sum(clause.data[0] in {"infrastructure.ipRegistration", "infrastructure.networkProbe"}
                             for clause in called)
        if external_calls and external_calls > self.service.settings.max_source_reads:
            raise QueryError("external_network_source_read_limit")
        placeholder = {name: outputs() for name in PROCEDURES}
        Validator(self.schema, self.parameters, placeholder).validate(self.query)
        arguments = {}
        for clause in called:
            name, expressions, _, _ = clause.data
            signature = PROCEDURES[name]
            if not signature["min_arguments"] <= len(expressions) <= signature["max_arguments"]:
                raise QueryError(f"invalid_procedure_arity: {name}; arguments={signature['arguments']}")
            if signature.get("row_arguments"):
                if any(node.op == "aggregate" for expression in expressions for node in walk(expression)):
                    raise QueryError("procedure_arguments_require_nonaggregate_expressions")
            else:
                arguments[id(clause)] = self.arguments(expressions)
        for clause in called:
            name = clause.data[0]
            if PROCEDURES[name].get("row_arguments"):
                self.prepare_identity(clause)
                continue
            args = arguments[id(clause)]
            self.stage = "acquire"
            source_filters = ()
            if (name == 'infrastructure.collection' and len(called) == 1 and not self.uses_resident
                    and len(self.query.branches) == 1 and self.query.branches[0][0] is clause
                    and args and getattr(self.service.settings, 'predicate_pushdown_enabled', False)):
                options = args[1] if len(args)>1 and isinstance(args[1],dict) else {}
                adapter = self.service.adapters.get('checkmk')
                projection = options.get('columns')
                non_null = set(adapter.capability.get('predicate_pushdown', {}).get('non_nullable_fields', {}).get(args[0], [])) if adapter else set()
                # Auto may merge another provider. Optimize only a sole live
                # native acquisition; neither resident rows nor joins qualify.
                if (options.get('freshness', self.freshness)=='live' and adapter
                        and isinstance(projection,list) and projection and all(field in non_null for field in projection)
                        and not set(options).intersection({'host','hosts','selector','table','time_range'})
                        and self.service.enabled('checkmk') and adapter.supports(args[0])
                        and not any(a.name!='checkmk' and a.supports(args[0]) and self.service.enabled(a.name)
                                    for a in self.service.adapters.values() if a.name!='cache')):
                    from .pushdown import compile_predicate
                    alias = next((alias for field,alias in clause.data[2] if field=='row'), None)
                    source_filters = compile_predicate(clause.data[3], alias, args[0], adapter.capability, self.parameters)
            acquired = await self.acquire(name, args, source_filters=source_filters)
            self.stage = "plan"
            self.materialize(clause, acquired)
            self.budget.check()
        if not self.resident and self.uses_resident:
            raise QueryError("topology2_not_published")
        if self.uses_resident and not getattr(self.service, "enabled", lambda _: True)("cache"):
            raise QueryError("resident_source_disabled")
        validator = Validator(self.schema, self.parameters, self.descriptors)
        output = validator.validate(self.query)
        await self.refresh_native_domains(validator, output)
        self.stage = "execute"
        result = await asyncio.to_thread(self.calculate)
        return self.service._retain(result, self.scope)

    def calculate(self):
        """Compute away from the event loop so progress/cancellation remain responsive."""
        executor = Executor(self.view, self.parameters, self.prepared, reference_sources=self.inputs)
        output = Validator(self.schema, self.parameters, self.descriptors).validate(self.query)
        frames = executor.run(self.query)
        result = executor.result(frames)
        result.pop("_frames", None)
        result["columns"] = list(output)
        from nerdush.topology2.query_schema import collection_type
        from nerdush.topology2.retained_values import merge_shape
        for column, declared_type in output.items():
            collection = collection_type(declared_type)
            kind = collection[1] if collection else declared_type
            if kind in self.schema.schema.kinds and kind != "AssetSet":
                descriptor = {"nodes": [kind]}
                merge_shape(result["graph_value_schema"], {"fields": {
                    column: {"items": descriptor} if collection else descriptor}})
        for column, kind in output.items():
            if kind in self.schema.schema.kinds and not any(row.get(column) is not None for row in result["rows"]):
                result["column_semantics"].setdefault(column, {})["record_kind"] = kind
        result["source_attempts"] = list(dict.fromkeys([*self.native_source_attempts,
            *(source for item in self.inputs for source in item.get("source_attempts", []))])) or (["resident"] if self.uses_resident else [])
        result["source_backed"] = self.uses_resident or any(
            item.get("source_backed", bool(item.get("source_attempts"))) for item in self.inputs)
        def input_generations(item):
            """Carry compact generation sets through saved combinations without copying history."""
            dependencies = [item, *(entry for entry in item.get("source_dependencies", []) if isinstance(entry, dict))]
            return {generation for entry in dependencies
                    for generation in ([entry["generation"]] if entry.get("generation") else entry.get("generations", []))}

        result["source_dependencies"] = [
            {**{key: deepcopy(item[key]) for key in ("source", "generation", "collected_at", "observed_at", "static_cache",
                                                    *REFRESH_METADATA)
                if key in item}, "result_ref": item.get("result_ref", item.get("source_result_ref")),
             **({"generations": sorted(input_generations(item))} if len(input_generations(item)) > 1 else {})}
            for item in self.inputs]
        for item in self.inputs:
            for dependency in refresh_dependencies(item):
                reference = dependency.get('result_ref')
                existing = next((entry for entry in result['source_dependencies']
                                 if reference and entry.get('result_ref') == reference), None)
                if existing is None:
                    result['source_dependencies'].append(deepcopy(dependency))
                else:
                    existing.update(deepcopy(dependency))
        result["metric_coverage"] = {host: metrics for item in self.inputs for host, metrics in item.get("metric_coverage", {}).items()}
        resolutions = {target: detail for item in self.inputs for target,detail in item.get('target_resolutions',{}).items()}
        if resolutions:
            result['target_resolutions'] = resolutions
            result['target_coverage'] = list(dict.fromkeys([*result.get('target_coverage',[]),
                *(detail['canonical_name'] for detail in resolutions.values()
                  if detail.get('status')=='verified' and detail.get('canonical_name'))]))
        if any(item.get('source_windows') for item in self.inputs):
            result['source_windows'] = [window for item in self.inputs for window in item.get('source_windows',[])]
        if any(item.get('predicate_pushdown') for item in self.inputs):
            result['predicate_pushdown'] = [item['predicate_pushdown'] for item in self.inputs if item.get('predicate_pushdown')]
        if any(item.get("selection_reuse") for item in self.inputs):
            result["selection_reuse"] = {"kind": "session"}
        generations = set().union(*(input_generations(item) for item in self.inputs))
        if self.resident and self.uses_resident:
            generations.add(self.resident.generation)
            if self.inputs:
                result["source_dependencies"].append({"source": "topology", "generation": self.resident.generation})
            failures = self.source_failures(executor)
            result["issues"].extend(failures)
            if failures:
                result["coverage"]["objects"] = "partial"
        if len(generations) == 1:
            result["generation"] = next(iter(generations))
        if self.inputs and not self.uses_resident:
            for key in ("collected_at", "observed_at", "static_cache"):
                if key in self.inputs[0] and all(item.get(key) == self.inputs[0][key] for item in self.inputs):
                    result[key] = deepcopy(self.inputs[0][key])
        for item in self.inputs:
            result.setdefault("entity_references", {}).update(item.get("entity_references", {}))
            result.setdefault("entity_locators", {}).update(item.get("entity_locators", {}))
            result["issues"].extend(item.get("issues", []))
            result["selection_limited"] = result["selection_limited"] or bool(item.get("selection_limited"))
            for dimension in ("objects", "fields", "predicates"):
                if item.get("coverage", {}).get(dimension) != "complete":
                    result["coverage"][dimension] = "partial"
        if (result["issues"] or any(item.get("query_complete") is False for item in self.inputs)
                or any(result["coverage"][key] != "complete" for key in ("objects", "fields", "predicates"))):
            result["query_complete"] = False
        if any(item.get("execution_status") in {"failed", "partial"} for item in self.inputs):
            result["execution_status"] = "partial"
        result = normalize_result(result, self.service.graph.observation_policy)
        self.evidence(result, frames, executor.dependency_reads)
        if self.catalog_result is not None:
            result["catalog"] = self.catalog_result
        if len(self.inputs) == 1 and self.inputs[0].get("counts") and "kind" in result["columns"]:
            # Monitoring counts describe the complete acquisition scope, not an
            # arbitrary transformed result. Preserve them only for an unchanged
            # complete projection of the acquired problem identities.
            original = self.inputs[0]
            def identity(row):
                """Compare the actual problem identity independently of preview."""
                return row.get("host"), row.get("service"), row.get("kind")
            if sorted(map(identity, result["rows"])) == sorted(map(identity, original.get("rows", []))):
                result["counts"], result["filters"] = original["counts"], original.get("filters", {})
        return result

    def source_failures(self, executor):
        """Select acquisition failures from declared paths and actual operands.

        Label dependencies also cover empty populations and failed predicates;
        successful output rows alone cannot prove acquisition completeness.
        The existing catalogue remains authoritative for collection queries.
        """
        failures = dict(getattr(self.resident.snapshot, "source_failures", {}))
        # Optional domain coverage is declared with the record schema. Query
        # execution or an empty collection never establishes successful acquisition.
        from nerdush.topology2.query_common import member
        for field, spec in self.schema.kinds.get("Snapshot", {}).get("fields", {}).items():
            definition = self.schema.kinds.get(spec["type"], {})
            status_field = definition.get("acquisition_field")
            if status_field is None:
                continue
            metadata = member(member(self.resident.snapshot, field), status_field)
            if member(metadata, "state") != "ok":
                failures[definition["source"]] = member(metadata, "reason") or member(metadata, "state") or "unknown_acquisition"
        if not failures:
            return []
        catalogue = self.service.graph.repository.reader.catalogue
        collection = getattr(catalogue, "collection", {})
        sources, paths = set(), set()
        host_scope = False
        for label in executor.scanned_labels:
            if label == "*":
                host_scope = True
                paths.add("")
                sources.update(spec.get("source") for spec in self.schema.kinds.values())
                continue
            sources.add(self.schema.kinds.get(label, {}).get("source"))
            locations, _ = self.view.label_paths(label, True)
            for path in locations or ():
                if path == "hosts" or path.startswith("hosts."):
                    host_scope = True
                    if path != "hosts":
                        paths.add(path.removeprefix("hosts."))
        for node, field in executor.dependency_reads:
            if node.origin is not None:
                continue
            spec = self.schema.kinds.get(node.kind, {})
            sources.add(spec.get("source"))
            field_spec = spec.get("fields", {}).get(field, {})
            declared = field_spec.get("type", "").removesuffix("?")
            from nerdush.topology2.query_schema import collection_type
            child = collection_type(declared)
            if (child[1] if child else declared) == "Host":
                host_scope = True
            sources.add(self.schema.kinds.get(child[1] if child else declared, {}).get("source"))
            for _, path in self.view.canonical_origins(node, field):
                host_scope = True
                paths.add(path)
        queries = {spec["query"] for path, spec in getattr(catalogue, "document", {}).get("paths", {}).items()
                   if any(not path or not selected or path == selected or path.startswith(selected + ".")
                          or selected.startswith(path + ".") for selected in paths)}
        if host_scope:
            queries.update(spec["query"] for spec in collection.values() if spec["required"])
        snapshot = self.resident.snapshot
        populations = [*snapshot.hosts.values(), *snapshot.monitoring_targets.values()]
        producers = {source for host in populations for source in host.sources}
        producers.update(spec.get("source") for spec in self.schema.kinds.values())
        known = set(getattr(catalogue, "queries", {})) | producers
        operands = []
        from nerdush.topology2.source_views import owner_key
        owner_names = {owner_key(snapshot, host): host.name for host in populations}
        for node, field in executor.dependency_reads:
            operands.extend((owner_names.get(owner, owner), path)
                            for owner, path in self.view.canonical_origins(node, field))
        result = []
        for source, failure in failures.items():
            role, _, owner = source.partition(":")
            query = collection.get(role, {}).get("query", source)
            if role == "dns":
                # Individual answers carry their own failures. A discovery bound
                # limits enumeration for that owner, not every returned binding.
                dns_reads = [(host, path) for host, path in operands
                             if path == "dns_names" or path.startswith("dns_names.")]
                limited = {part.strip().split(":", 1)[1] for part in str(failure).split(";")
                           if part.strip().startswith("dns_reference_limit:")}
                relevant = any(host in limited for host, _ in dns_reads)
                relevant |= "dns" in sources and not snapshot.dns_lookups
                if not relevant:
                    continue
                failure = "DNS name enumeration is incomplete for the selected host" if dns_reads else str(failure)
            elif role in producers and role not in collection:
                selected = [host for host in populations if not owner or host.name == owner]
                relevant = role in sources
                for host in selected:
                    evidence = host.sources.get(role)
                    branches = set(evidence.coverage) if evidence else set()
                    for name, path in operands:
                        if name != host.name:
                            continue
                        if path == "sources" or path.startswith("sources." + role):
                            relevant = True
                        relevant |= any(path == branch or path.startswith(branch + ".") or branch.startswith(path + ".")
                                        for branch in branches if branch != "$host")
                if not relevant:
                    continue
            elif not (source in sources or query in queries or query not in known):
                continue
            result.append({"source": source, "code": "retained_source_failure", "message": str(failure)})
        return result

    def evidence(self, result, frames, dependency_reads=()):
        """Preserve every operand's origin through filtering, joining and aggregation."""
        observations = result["observations"]
        observations.setdefault("row_overrides", {})
        if self.inputs and not self.uses_resident:
            # Local transformations and source projections inherit actual input
            # observations; executing them is not another inventory observation.
            observations["groups"] = {}
            observations["default_evidence_ids"] = list(dict.fromkeys(
                reference for item in self.inputs
                for reference in item.get("observations", {}).get("default_evidence_ids", [])))
            for override in observations["row_overrides"].values():
                override.pop("evidence_ids", None)
        for item in self.inputs:
            observations["groups"].update(deepcopy(item.get("observations", {}).get("groups", {})))
        origins = {}
        if self.resident:
            snapshot = self.resident.snapshot
            staged = (snapshot._inventory_origins or {}) if hasattr(snapshot, "_inventory_origins") else getattr(snapshot, "inventory_origins", {})
            for (host, branch), entries in staged.items():
                for leaf, origin in entries.items():
                    origins.setdefault(host, {})[f"{branch}.{leaf}".strip(".")] = origin
            # A source contribution has its own observations. Querying it must
            # not inherit the preferred canonical value's source or timestamp.
            from nerdush.topology2.source_views import origins_mapping, owner_key
            populations = [*snapshot.hosts.values(), *getattr(snapshot, 'monitoring_targets', {}).values()]
            name_counts = {}
            for host in populations:
                name_counts[host.name] = name_counts.get(host.name, 0) + 1
            for host in populations:
                key = owner_key(snapshot, host)
                # Staging fixtures may still supply the compatibility table.
                # Published records retain their own source-owned resolution.
                selected = dict(origins.get(host.name, {})) if name_counts[host.name] == 1 else {}
                for branch, record in getattr(getattr(host, 'resolution', None), 'branches', {}).items():
                    selected.update({f"{'' if branch == '$host' else branch}.{leaf}".strip('.'): origin
                                     for leaf, origin in origins_mapping(record.origins).items()})
                origins[key] = selected
                for source, evidence in getattr(host, "sources", {}).items():
                    for branch, coverage in evidence.coverage.items():
                        base = f"sources.{source}.patch"
                        if branch != "$host":
                            base += "." + branch
                        for leaf, origin in origins_mapping(coverage.origins).items():
                            selected[f"{base}.{leaf}".strip(".")] = origin
                if name_counts[host.name] == 1:
                    origins[host.name] = selected
        static_cells = {}
        selection_ids = [reference for item in self.inputs
                         for reference in item.get("observations", {}).get("selection", {}).get("evidence_ids", [])]

        def references(reads):
            """Resolve external cell evidence and resident leaf contributions."""
            ids, retained = [], {}
            for node, field in reads:
                if not isinstance(node, Node):
                    continue
                if node.host is None and node.origin is None:
                    for contribution in self.view.selected_record_origins(node, field):
                        retained[repr(contribution)] = contribution
                if node.path.startswith(("dns_lookups.", "dns_resolutions.")):
                    from nerdush.topology2.dns_enrichment import node_origins
                    for contribution in node_origins(self.resident.snapshot, node.path):
                        retained[repr(contribution)] = contribution
                path = ".".join(part for part in (node.path, field) if part)
                if node.origin is not None:
                    source, offset = node.origin
                    ids.extend(inherited_evidence(self.inputs[source].get("observations", {}), offset, path))
                else:
                    for host, canonical in self.view.canonical_origins(node, field):
                        entries = origins.get(host, {})
                        current = canonical
                        matched = []
                        while current:
                            if current in entries:
                                matched.append(entries[current])
                                break
                            current = current.rpartition(".")[0]
                        matched.extend(origin for leaf, origin in entries.items() if not canonical or leaf.startswith(canonical + "."))
                        for origin in matched:
                            for contribution in origin.get("contributors", [origin]):
                                retained[repr(contribution)] = contribution
            return list(dict.fromkeys(ids)), list(retained.values())

        ids, retained = references(dependency_reads)
        selection_ids.extend(ids)
        if retained:
            # Reuse the existing attachment contract to retain predicate and
            # zero-row evidence without fabricating an output record.
            selection_result = {"observations": {"groups": {}, "row_overrides": {}}}
            attach(selection_result, self.service.graph.observation_policy, {"0": {"selection": retained}})
            observations["groups"].update(selection_result["observations"]["groups"])
            selection_ids.extend(selection_result["observations"]["row_overrides"]["0"]["cells"]["selection"]["evidence_ids"])
        for index, frame in enumerate(frames):
            for column, reads in frame.reads.items():
                ids, retained = references(reads)
                if ids:
                    observations["row_overrides"].setdefault(str(index), {}).setdefault("cells", {})[column] = {"evidence_ids": ids}
                if retained:
                    static_cells.setdefault(str(index), {})[column] = retained
            ids, retained = references(frame.selection)
            selection_ids.extend(ids)
            if retained:
                for column in frame.values:
                    static_cells.setdefault(str(index), {}).setdefault(column, []).extend(retained)
        attach(result, self.service.graph.observation_policy, static_cells)
        observations.setdefault("selection", {})["evidence_ids"] = list(dict.fromkeys(selection_ids))
        observations["assessments"] = assess_groups(observations["groups"])
        used = selected_evidence(observations, len(frames), rows=result['rows'])
        assessed = {key: value for key, value in observations["assessments"]["by_evidence"].items() if key in used}
        statuses = {value["freshness"] for value in assessed.values()}
        result["freshness"] = {"status": next(iter(statuses)) if len(statuses) == 1 else "mixed" if statuses else "unknown",
                               "by_evidence": assessed, "evaluated_at": observations["assessments"]["evaluated_at"]}


async def execute(service, query, *, parameters=None, freshness=None, scope):
    """One deadline covers parsing, acquisition, computation and retention."""
    from .engine import issue
    request = None
    try:
        async with asyncio.timeout(service.graph.limits.timeout_seconds):
            request = CypherRequest(service, query, {} if parameters is None else parameters,
                                    freshness or service.standard.defaults["request"]["freshness"], scope)
            return await request.run()
    except (QueryError, ValueError, TypeError, KeyError, ArithmeticError, RecursionError, Topology2Unavailable) as exc:
        return service._failure(issue("query", "invalid_query", str(exc), stage=request.stage if request else "plan"))
    except TimeoutError:
        return service._failure(issue("query", "query_timeout", "Cypher query deadline exceeded"))


async def execute_graph(graph, query, *, parameters=None, scope):
    """Use the same compiler on the optional resident-only topology tool."""
    service = SimpleNamespace(graph=graph, repository=graph.repository, adapters={}, protocol={}, resident_only=True,
        standard=SimpleNamespace(defaults={"request": {"freshness": "snapshot"}}),
        result=lambda reference, scope: graph.result(reference, scope=scope),
        _retain=lambda result, scope: graph.retain_report(result, scope=scope),
        _failure=lambda *issues: {"rows": [], "issues": list(issues), "error": issues[0]["message"],
                                 "query_complete": False, "execution_status": "failed"})
    return await execute(service, query, parameters=parameters, scope=scope)

