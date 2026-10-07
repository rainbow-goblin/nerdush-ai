"""Compile one extended LQL request against the union of declared source fields.

Source discovery describes capabilities; it does not inspect row values to guess
which paths a model meant. Dependency recording uses the existing typed compiler
so quoted predicates, aliases and collection functions follow identical rules.
"""
from __future__ import annotations

import ast
import re
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from nerdush.topology2.query_common import QueryError, WorkBudget
from nerdush.topology2.query_expressions import expressions, path_parts, split_top
from nerdush.topology2.query_language import compile_plan
from nerdush.topology2.query_schema import QuerySchema, collection_type


@dataclass(frozen=True)
class Request:
    """Preserve native stack operations and separate acquisition directives."""

    path: str
    query: str
    headers: tuple[tuple[str, str], ...]
    freshness: str
    host: str | None = None
    time_range: str | None = None
    result_ref: str | None = None
    combine: dict | None = None
    on: tuple[dict[str, str], ...] = ()
    schema_scope: str | None = None
    options: dict[str, str] = field(default_factory=dict)


def parse(query: str, max_bytes: int, protocol: dict, default_freshness: str) -> Request:
    """Validate framing from YAML before compiling native clauses exactly once."""
    if not isinstance(query, str) or len(query.encode("utf-8")) > max_bytes:
        raise QueryError("query_bytes_limit")
    query = query.replace("\r\n", "\n")
    if any(ord(char) < 32 and char not in "\n\t" for char in query):
        raise QueryError("query_contains_control_character")
    lines = query.strip("\n").split("\n")
    command, separator, target = lines[0].partition(" ")
    if command != protocol["command"] or not separator:
        raise QueryError("provide_one_read_only_GET_collection")
    bits = target.strip().split()
    if not bits or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", bits[0]):
        raise QueryError("invalid_collection")
    path = bits[0]
    if len(bits) > 1 and path != "schema":
        raise QueryError("invalid_collection")
    if len(bits) > 2 or (len(bits) == 2 and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", bits[1])):
        raise QueryError("invalid_schema_scope")
    native, headers, options = [f"{command} {path}"], [], {}
    directives: dict[str, Any] = {"freshness": default_freshness}
    seen = set()
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if not colon or name not in protocol["headers"]:
            raise QueryError(f"unsupported_header: {name}")
        spec = protocol["headers"][name]
        value = value.strip()
        if not spec["repeat"] and name in seen:
            raise QueryError(f"duplicate_header: {name}")
        if spec.get("paths") and path not in spec["paths"]:
            raise QueryError(f"header_not_available_for_collection: {name}")
        seen.add(name)
        if "enum" in spec and value not in protocol["enums"][spec["enum"]]:
            raise QueryError(f"invalid_header_value: {name}")
        if spec.get("native"):
            headers.append((name, value))
            native.append(f"{name}: {value}".rstrip())
        elif spec["attribute"] == "option":
            options[name] = value
        else:
            if not value:
                raise QueryError(f"empty_header: {name}")
            directives[spec["attribute"]] = value
    if default_freshness not in protocol["enums"]["requested_freshness"]:
        raise QueryError("invalid_configured_freshness")
    if path == "schema" and seen:
        raise QueryError("schema_has_no_headers")
    combination = None
    if "combine" in directives:
        parts = directives.pop("combine").split()
        if len(parts) != 2 or parts[0] not in protocol["enums"]["combination"]:
            raise QueryError("Combine_requires_operation_and_reference")
        combination = {"how": parts[0], "result_ref": parts[1]}
    keys = []
    if "on" in directives:
        for clause in split_top(directives.pop("on")):
            left, equals, right = clause.partition("=")
            if not equals or not left.strip() or not right.strip():
                raise QueryError("On_requires_left_equals_right_keys")
            for key in (left.strip(), right.strip()):
                try:
                    path_parts(ast.parse(key, mode="eval").body)
                except (SyntaxError, QueryError) as exc:
                    raise QueryError("On_requires_scalar_field_paths") from exc
            keys.append({"left": left.strip(), "right": right.strip()})
    if keys and not combination:
        raise QueryError("On_requires_Combine")
    if combination and combination["how"] == "union" and keys:
        raise QueryError("union_has_no_join_keys")
    if combination and combination["how"] != "union" and not keys:
        raise QueryError("join_requires_scalar_keys")
    if combination:
        combination["on"] = keys
    if path == "result":
        if not directives.get("result_ref"):
            raise QueryError("GET_result_requires_ResultRef")
        if directives.get("host") or directives.get("time_range") or directives["freshness"] != default_freshness:
            raise QueryError("retained_result_has_no_acquisition_directives")
    elif directives.get("result_ref") or combination:
        raise QueryError("ResultRef_and_Combine_require_GET_result")
    return Request(path, "\n".join(native), tuple(headers), **directives,
                   combine=combination, on=tuple(keys), schema_scope=bits[1] if len(bits) == 2 else None,
                   options=options)


class DependencySchema(QuerySchema):
    """Record declared accesses in all copies made by the shared LQL compiler."""

    def path_type(self, kind: str, path: list[str]) -> str:
        """Resolve types first and then record source paths, never raw query tokens."""
        declared = super().path_type(kind, path)
        if path:
            if path[0] == "value" and "value" not in self.kinds.get(kind, {}).get("fields", {}):
                path = path[1:]
            if not path:
                return declared
            if path[0] == "parent":
                depth = next((index for index, segment in enumerate(path) if segment != "parent"), len(path))
                owner_index = len(self.ancestors) - depth
                prefix = self.dependency_owner_prefixes[owner_index]
                if prefix is not None:
                    self.dependencies.add(".".join((*prefix, *path[depth:])))
                    return declared
                inside = len(self.ancestors) - self.root_ancestor_count
                path = [*("parent" for _ in range(depth - inside)), *path[depth:]]
            elif path[0] in {ancestor.lower() for ancestor in self.ancestors if ancestor != "Snapshot"}:
                owner_index = next(index for index in reversed(range(len(self.ancestors)))
                                   if self.ancestors[index].lower() == path[0])
                prefix = self.dependency_owner_prefixes[owner_index]
                if prefix is not None:
                    self.dependencies.add(".".join((*prefix, *path[1:])))
                    return declared
            global_aliases = {"host", "parent", "key", "value", *getattr(self, "root_aliases", ())}
            prefix = self.dependency_prefix if path[0] not in global_aliases else ()
            self.dependencies.add(".".join((*prefix, *path)))
        return declared

    def child_scope(self, kind: str, path: list[str]):
        """Keep collection predicate accesses under the owning input branch."""
        child_kind, child = super().child_scope(kind, path)
        prefix = self.dependency_prefix
        owners = list(self.dependency_owner_prefixes)
        for segment in path:
            owners.append(prefix)
            prefix = (*prefix, segment)
        child.dependency_owner_prefixes = tuple(owners)
        child.dependency_prefix = (*self.dependency_prefix, *path)
        return child_kind, child


def tracking_schema(schema: QuerySchema) -> DependencySchema:
    """Copy declarations while sharing dependency collection across scoped views."""
    result = DependencySchema.__new__(DependencySchema)
    result.__dict__.update(deepcopy(schema.__dict__))
    result.dependencies = set()
    result.dependency_prefix = ()
    result.root_ancestor_count = len(result.ancestors)
    result.dependency_owner_prefixes = tuple(None for _ in result.ancestors)
    result.root_aliases = tuple(kind.lower() for kind in result.ancestors if kind != "Snapshot")
    return result


def _overlay(schema: QuerySchema, kind: str, path: str, spec: dict) -> None:
    """Extend record branches from declared source paths without runtime inference."""
    parts = path.split(".")
    if parts[0] == "host" and "Host" in schema.kinds:
        kind, parts = "Host", parts[1:]
    if not parts:
        return
    for segment in parts[:-1]:
        fields = schema.kinds.setdefault(kind, {"fields": {}})["fields"]
        existing = fields.get(segment)
        if existing:
            declared = existing["type"].removesuffix("?")
            collection = collection_type(declared)
            if collection:
                kind = collection[1]
            elif declared in schema.kinds:
                kind = declared
            else:
                # A scalar declaration must not be changed into a branch.
                return
        else:
            child = f"{kind}_{segment}"
            fields[segment] = {"type": child}
            schema.kinds.setdefault(child, {"fields": {}})
            kind = child
    schema.kinds.setdefault(kind, {"fields": {}})["fields"].setdefault(parts[-1], deepcopy(spec))


def unified_schema(graph_schema: QuerySchema, path: str, descriptions: list[dict]) -> tuple[DependencySchema, str]:
    """Union capabilities while retaining resident typed traversal and owner scope."""
    schema = deepcopy(graph_schema)
    try:
        kind, scoped = schema.traversal(path.split("."))
        # Final-selection lineage uses a merged input index, so expose the
        # source's original collection key as an explicit fetched record field.
        scoped.kinds[kind]["fields"].setdefault("key", {"type": scoped.key_type})
    except QueryError:
        kind = "InfrastructureRow"
        schema.kinds[kind] = {"fields": {}}
        schema.kinds["Snapshot"]["fields"][path] = {"type": f"list[{kind}]"}
        scoped = schema.scoped(("Snapshot",))
        scoped.ancestor_keys = ("str",)
        scoped.key_type = "int"
    for description in descriptions:
        fields = description.get("fields", description)
        for field_path, declaration in fields.items():
            if isinstance(declaration, str):
                declaration = {"type": declaration}
            if isinstance(declaration, dict) and isinstance(declaration.get("type"), str):
                _overlay(scoped, kind, field_path, declaration)
    scoped.roots = scoped.kinds["Snapshot"]["fields"]
    return tracking_schema(scoped), kind


@dataclass(frozen=True)
class Plan:
    """One validated executable plan with exact source dependency paths."""

    schema: DependencySchema
    kind: str
    compiled: tuple
    dependencies: tuple[str, ...]
    budget: WorkBudget


def _validate_expression_types(expression) -> str:
    """Detect deterministic operand errors before an empty selection can hide them."""
    numeric = {"int", "float", "decimal", "unknown"}

    def infer(node):
        """Infer supported AST nodes against the compiler's resolved typed scope."""
        if isinstance(node, (ast.Name, ast.Attribute)):
            return expression.schema.path_type(expression.kind, path_parts(node))
        if isinstance(node, ast.Constant):
            return "bool" if type(node.value) is bool else "int" if type(node.value) is int else (
                "float" if type(node.value) is float else "str" if isinstance(node.value, str) else "unknown")
        if isinstance(node, ast.BinOp):
            if infer(node.left) not in numeric or infer(node.right) not in numeric:
                raise QueryError("arithmetic_requires_numbers")
            return "float"
        if isinstance(node, ast.UnaryOp):
            result = infer(node.operand)
            if result not in numeric:
                raise QueryError("arithmetic_requires_numbers")
            return result
        if isinstance(node, ast.Call):
            name = node.func.id
            if name == "len":
                declared = infer(node.args[0])
                if declared not in {"str", "unknown"} and collection_type(declared) is None:
                    raise QueryError("len_requires_collection")
                return "int"
            if name == "perf":
                declared = infer(node.args[0])
                if declared not in {"str", "unknown"} and not declared.startswith("map[") and declared not in expression.schema.kinds:
                    raise QueryError("perf_requires_mapping_or_perf_data")
                return "decimal"
            if name == "sum_where":
                field = expression.calls[id(node)][2]
                if _validate_expression_types(field) not in numeric:
                    raise QueryError("collection_sum_requires_numbers")
                return "decimal"
            return "bool" if name in {"any_where", "all_where"} else "int"
        raise QueryError("unsupported_expression")

    return infer(expression.tree)


def plan(query: str, schema: QuerySchema, kind: str, limits, *, budget=None) -> Plan:
    """Validate aliases, expressions and filters even when all sources are empty."""
    scoped = tracking_schema(schema)
    work = budget if budget is not None else WorkBudget(limits)
    compiled = compile_plan(query.strip().splitlines()[1:], scoped, kind, work)
    columns, _, stats, groups, order, _ = compiled
    for expression, _ in columns:
        _validate_expression_types(expression)
    for expression, _ in groups:
        declared = _validate_expression_types(expression)
        if declared in scoped.kinds or collection_type(declared):
            raise QueryError("group_by_requires_scalar")
    for operation, expression, _, _ in stats:
        if expression is not None:
            declared = _validate_expression_types(expression)
            if operation in {"sum", "avg", "std", "suminv", "avginv"} and declared not in {"int", "float", "decimal", "unknown"}:
                raise QueryError("statistic_requires_numbers")
            if operation in {"count_distinct", "min", "max"} and (declared in scoped.kinds or collection_type(declared)):
                raise QueryError("statistic_requires_scalar")
    for expression, _ in order:
        if not isinstance(expression, str):
            declared = _validate_expression_types(expression)
            if declared in scoped.kinds or collection_type(declared):
                raise QueryError("order_requires_scalar")
    paths = sorted(scoped.dependencies)
    # Collection functions need the complete parent branch. Fetching child
    # predicate leaves independently would lose their record correlations.
    dependencies = tuple(path for path in paths if not any(path.startswith(parent + ".")
                                                          for parent in paths if parent != path))
    return Plan(scoped, kind, compiled, dependencies, work)


def capability_paths(description: dict, dependencies: tuple[str, ...]) -> tuple[str, ...]:
    """Return requested paths that a source can supply, including declared branches."""
    fields = description.get("fields", description)
    selected = []
    for path in dependencies:
        if path in fields:
            selected.append(path)
            continue
        declared_parent = any(path.startswith(field + ".") and collection_type(spec.get("type", "")) is None
                              for field, spec in fields.items() if isinstance(spec, dict) and spec.get("type")
                              and spec["type"] not in {"str", "int", "float", "bool", "decimal", "unknown"})
        if declared_parent:
            selected.append(path)
            continue
        # A flat collector declaration may supply only leaves of a requested
        # branch. Reading its declared descendants reconstructs that branch;
        # it does not invent support for undeclared leaf fields.
        descendants = sorted(field for field in fields if field.startswith(path + "."))
        selected.extend(field for field in descendants if not any(field.startswith(parent + ".")
                                                                  for parent in descendants if parent != field))
    return tuple(dict.fromkeys(selected))


def native_safe(request: Request, description: dict, protocol: dict) -> bool:
    """Delegate only the native subset whose meaning is unchanged by Livestatus."""
    capability = protocol["source_capabilities"]["checkmk"]
    fields = description.get("fields", description)
    if request.host or request.time_range or request.combine or request.result_ref:
        return False
    for name, value in request.headers:
        if name not in capability["native_headers"]:
            return False
        if name == "Columns":
            if "," in value:
                return False
            try:
                selections = expressions(value)
            except QueryError:
                return False
            if any(expr != label or expr not in fields or "." in expr for expr, label in selections):
                return False
        if name in {"Filter", "Stats"}:
            if name == "Stats":
                selections = expressions(value, whitespace_columns=False)
                if len(selections) != 1 or selections[0][0] != selections[0][1]:
                    return False
            bits = value.split(None, 2)
            if name == "Stats" and bits and bits[0] in capability["native_statistics"]:
                if len(bits) != 2 or bits[1] not in fields:
                    return False
                if fields[bits[1]].get("type") not in {"int", "float", "decimal"}:
                    return False
            # Extended LQL decodes quoted typed literals. Native Livestatus
            # treats literal text differently; do not delegate quoted operands.
            elif (len(bits) != 3 or bits[0] not in fields or bits[1] not in capability["native_operators"]
                  or bits[2].startswith(("\"", "'"))):
                return False
        if name == "OrderBy":
            pieces = value.split()
            if len(pieces) not in {1, 2} or pieces[0] not in fields:
                return False
            if len(pieces) == 2 and pieces[1].lower() not in {"asc", "desc"}:
                return False
    return True
