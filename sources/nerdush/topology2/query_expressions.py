"""Typed, pure LQL expressions and exact operator tokenization."""
from __future__ import annotations

import ast
import ipaddress
import json
import operator
import re
from decimal import Decimal, InvalidOperation

import regex

from .query_common import QueryError, member


def split_top(text, delimiter=",", *, spans=False):
    """Split outside quotes and parentheses, keeping call arguments and quoted commas."""
    result, start, depth, quote, escaped = [], 0, 0, None, False
    for index, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in {"'", '"'}:
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                raise QueryError("unbalanced_expression")
        elif (char == delimiter or (delimiter is None and char.isspace())) and depth == 0:
            result.append((text[start:index].strip(), start, index) if spans else text[start:index].strip())
            start = index + 1
    if quote or depth:
        raise QueryError("unbalanced_expression")
    result.append((text[start:].strip(), start, len(text)) if spans else text[start:].strip())
    return result


def expressions(text, *, whitespace_columns=True):
    """Parse AS only outside expressions; preserve legacy simple whitespace columns."""
    parts = split_top(text)
    if whitespace_columns and len(parts) == 1 and re.fullmatch(r"[A-Za-z_][\w.]*(?:\s+[A-Za-z_][\w.]*)+", text.strip()) and not re.search(r"\sAS\s", text, re.IGNORECASE):
        parts = text.split()
    result = []
    for part in parts:
        tokens = split_top(part, " ")
        positions = [i for i, token in enumerate(tokens) if token.upper() == "AS"]
        if positions:
            if len(positions) != 1:
                raise QueryError("invalid_column")
            pos = positions[0]
            expression, label = " ".join(tokens[:pos]).strip(), " ".join(tokens[pos + 1:]).strip()
        else:
            expression, label = part.strip(), part.strip()
        if not expression or not label or (positions and not re.fullmatch(r"[A-Za-z_]\w*", label)):
            raise QueryError("invalid_column")
        result.append((expression, label))
    if len({label for _, label in result}) != len(result):
        raise QueryError("duplicate_result_columns")
    return result


def path_parts(node):
    """Extract an explicit field path without permitting executable Python attributes."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.insert(0, node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        raise QueryError("only_declared_field_paths_are_available")
    return [node.id, *parts]


def expression_tree(text):
    """Keep declared source paths usable when a segment is a Python keyword.

    The private expression grammar uses Python's parser but never executes its
    AST. Native field names such as log.class are identifiers, not Python code;
    the ordinary schema validation below still checks every path segment.
    """
    try:
        return ast.parse(text, mode="eval").body
    except SyntaxError:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", text):
            raise
        parts = text.split(".")
        node = ast.Name(id=parts[0], ctx=ast.Load())
        for part in parts[1:]:
            node = ast.Attribute(value=node, attr=part, ctx=ast.Load())
        return node


class Expression:
    """Compile field paths, bounded arithmetic and typed collection functions."""

    def __init__(self, text, schema, kind, budget=None):
        """Resolve aliases and validate the complete AST before data access."""
        self.text, self.schema, self.kind, self.budget = text.strip(), schema, kind, budget
        self.calls, seen = {}, set()
        while self.text in schema.aliases:
            if self.text in seen:
                raise QueryError("cyclic_column_alias")
            seen.add(self.text)
            replacement = schema.aliases[self.text]
            if replacement == self.text:
                break
            self.text = replacement
        try:
            self.tree = expression_tree(self.text)
        except (SyntaxError, RecursionError) as exc:
            raise QueryError(f"invalid_expression: {self.text}") from exc
        self.expanded_nodes = 0
        self.tree = self._expand_aliases(self.tree, schema.aliases, set())
        self.tree = self._expand_field_aliases(self.tree)
        if budget and sum(1 for _ in ast.walk(self.tree)) > budget.limits.max_expression_nodes:
            raise QueryError("expression_node_limit")
        self.value_type = self._validate(self.tree, schema, kind)
        self.cache_key = (kind, tuple(schema.ancestors), schema.key_type, ast.dump(self.tree))

    @property
    def observation_paths(self):
        """Expose resolved operands; function names and literals are not data paths."""
        paths = set()

        def collection_owners(node):
            """Rebase child predicates that read measured siblings through owner aliases."""
            if id(node) not in self.calls:
                return
            from .query_schema import collection_type

            path, predicate, field = self.calls[id(node)]
            kinds = list(self.schema.ancestors)
            prefixes = [".".join(["parent"] * (len(kinds) - index)) for index in range(len(kinds))]
            current, prefix = self.kind, ""
            for segment in path:
                kinds.append(current)
                prefixes.append(prefix)
                declared = self.schema.kinds[current]["fields"][segment]["type"].removesuffix("?")
                collection = collection_type(declared)
                current = collection[1] if collection else declared
                prefix = f"{prefix}.{segment}".strip(".")
            dependencies = set(getattr(predicate, "observation_paths", ()))
            dependencies.update(field.observation_paths if field else ())
            for dependency in dependencies:
                parts = dependency.split(".")
                if parts[0] == "host":
                    paths.add(dependency)
                    continue
                if parts[0] == "parent":
                    depth = 0
                    while parts and parts[0] == "parent":
                        parts.pop(0)
                        depth += 1
                    base = prefixes[-depth]
                elif parts[0] in {kind.lower() for kind in kinds if kind != "Snapshot"}:
                    alias = parts.pop(0)
                    base = prefixes[next(index for index in reversed(range(len(kinds))) if kinds[index].lower() == alias)]
                else:
                    # Local child fields already belong to the measured parent
                    # collection, whose operand is retained as a whole branch.
                    continue
                paths.add(".".join([base, *parts]).strip("."))

        def visit(node):
            """Read the compiled tree so arithmetic aliases keep their source fields."""
            if isinstance(node, (ast.Name, ast.Attribute)):
                paths.add(".".join(path_parts(node)))
            elif isinstance(node, ast.Call):
                for argument in node.args:
                    visit(argument)
                collection_owners(node)
            else:
                for child in ast.iter_child_nodes(node):
                    visit(child)

        visit(self.tree)
        return tuple(sorted(paths))

    def _expand_aliases(self, node, aliases, stack):
        """Expand scalar alias operands while leaving declared attribute-path owners intact."""
        if self.budget:
            self.budget.check()
            self.expanded_nodes += 1
            if self.expanded_nodes > self.budget.limits.max_expression_nodes:
                raise QueryError("expression_node_limit")
        if isinstance(node, ast.Name) and node.id in aliases and aliases[node.id] != node.id:
            if node.id in stack:
                raise QueryError("cyclic_column_alias")
            try:
                replacement = expression_tree(aliases[node.id])
            except SyntaxError as exc:
                raise QueryError("invalid_column_alias") from exc
            return self._expand_aliases(replacement, aliases, stack | {node.id})
        if isinstance(node, ast.Attribute):
            return node
        if isinstance(node, ast.Call):
            node.args = [self._expand_aliases(arg, aliases, stack) for arg in node.args]
        elif isinstance(node, ast.BinOp):
            node.left = self._expand_aliases(node.left, aliases, stack)
            node.right = self._expand_aliases(node.right, aliases, stack)
        elif isinstance(node, ast.UnaryOp):
            node.operand = self._expand_aliases(node.operand, aliases, stack)
        return node

    def _expand_field_aliases(self, node):
        """Compile declared field aliases to original operands for values and lineage."""
        if isinstance(node, (ast.Name, ast.Attribute)):
            path = self.schema.canonical_path(self.kind, path_parts(node))
            result = ast.Name(id=path[0], ctx=ast.Load())
            for name in path[1:]:
                result = ast.Attribute(value=result, attr=name, ctx=ast.Load())
            return result
        if isinstance(node, ast.Call):
            node.args = [self._expand_field_aliases(arg) for arg in node.args]
        elif isinstance(node, ast.BinOp):
            node.left = self._expand_field_aliases(node.left)
            node.right = self._expand_field_aliases(node.right)
        elif isinstance(node, ast.UnaryOp):
            node.operand = self._expand_field_aliases(node.operand)
        return node

    def _validate(self, node, schema, kind):
        """Return the expression type and compile predicates in each child record's scope."""
        if isinstance(node, (ast.Name, ast.Attribute)):
            return schema.path_type(kind, path_parts(node))
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float, str, bool, type(None))):
            return "bool" if type(node.value) is bool else "int" if type(node.value) is int else "float" if type(node.value) is float else "str" if isinstance(node.value, str) else "unknown"
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod)):
            self._validate(node.left, schema, kind)
            self._validate(node.right, schema, kind)
            return "float"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return self._validate(node.operand, schema, kind)
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.keywords:
            raise QueryError("unsupported_expression: use declared fields and pure query functions")
        name, args = node.func.id, node.args
        if name == "len" and len(args) == 1:
            self._validate(args[0], schema, kind)
            return "int"
        if name == "perf" and len(args) == 2 and isinstance(args[1], ast.Constant) and isinstance(args[1].value, str):
            self._validate(args[0], schema, kind)
            return "decimal"
        if name not in {"any_where", "all_where", "count_where", "count_known_where", "count_unknown_where", "sum_where"} or len(args) != (3 if name == "sum_where" else 2):
            raise QueryError("unsupported_expression: invalid function or argument count")
        path = path_parts(args[0])
        child_kind, child_schema = schema.child_scope(kind, path)
        if not isinstance(args[1], ast.Constant) or not isinstance(args[1].value, str):
            raise QueryError("collection_predicate_must_be_string")
        predicate = condition(args[1].value, child_schema, child_kind, self.budget)
        field = None
        if name == "sum_where":
            if not isinstance(args[2], ast.Constant) or not isinstance(args[2].value, str):
                raise QueryError("collection_sum_field_must_be_string")
            field = Expression(args[2].value, child_schema, child_kind, self.budget)
        self.calls[id(node)] = (path, predicate, field)
        return "bool" if name in {"any_where", "all_where"} else "int" if name.startswith("count_") else "decimal"

    def value(self, record, context):
        """Memoize observations of pure values per record/context for this query only."""
        cache_key = (self.cache_key, id(record), id(context))
        if self.budget:
            self.budget.check()
            if cache_key in self.budget.cache:
                return self.budget.cache[cache_key][0]

        def read(node):
            """Interpret supported AST nodes without eval, property calls or source I/O."""
            if self.budget:
                self.budget.check()
            if isinstance(node, ast.Name):
                if (node.id == "host" and "host" not in self.schema.kinds.get(self.kind, {}).get("fields", {})
                        and "Host" in self.schema.kinds):
                    return context.host
                if node.id == "key" and "key" not in self.schema.kinds.get(self.kind, {}).get("fields", {}):
                    return context.key
                if node.id == "parent":
                    return context.parent
                if node.id == "value" and "value" not in self.schema.kinds.get(self.kind, {}).get("fields", {}):
                    return record
                if node.id in {k.lower() for k in self.schema.ancestors if k != "Snapshot"}:
                    return context.ancestor(node.id)
                return member(record, node.id)
            if isinstance(node, ast.Attribute):
                return member(read(node.value), node.attr)
            if isinstance(node, ast.Constant):
                return node.value
            if isinstance(node, ast.Call):
                name = node.func.id
                if name in {"len", "perf"}:
                    value = read(node.args[0])
                    if value is None:
                        return None
                    if name == "len":
                        if not isinstance(value, (dict, list, tuple, set, frozenset, str)):
                            raise QueryError("len_requires_collection")
                        return len(value)
                    return metric_value(value, node.args[1].value)
                path, predicate, field = self.calls[id(node)]
                from .query_schema import collection_type

                value, owner, current_kind = record, context, self.kind
                for index, segment in enumerate(path):
                    child = member(value, segment)
                    declared = self.schema.kinds[current_kind]["fields"][segment]["type"].removesuffix("?")
                    collection = collection_type(declared)
                    current_kind = collection[1] if collection else declared
                    if index < len(path) - 1:
                        owner = owner.child(child, None, kind=current_kind)
                    value = child
                if value is None:
                    return None
                if not isinstance(value, (dict, list, tuple, set, frozenset)):
                    raise QueryError("collection_function_requires_collection")
                outcomes, total, unknown = [], 0, False
                children = value.items() if isinstance(value, dict) else enumerate(value)
                for key, child in children:
                    if self.budget:
                        self.budget.check()
                    child_context = owner.child(child, key, kind=current_kind)
                    outcome = predicate(child, child_context)
                    outcomes.append(outcome)
                    unknown |= outcome is None
                    if outcome is True:
                        v = field.value(child, child_context) if field else 1
                        if v is None:
                            unknown = True
                        elif not isinstance(v, (int, float, Decimal)) or isinstance(v, bool):
                            raise QueryError("collection_sum_requires_numbers")
                        else:
                            if isinstance(total, Decimal) or isinstance(v, Decimal):
                                total = Decimal(str(total)) if isinstance(total, float) else total
                                v = Decimal(str(v)) if isinstance(v, float) else v
                            total += v
                if name == "any_where":
                    return True if True in outcomes else None if unknown else False
                if name == "all_where":
                    return False if False in outcomes else None if unknown else True
                if name == "count_known_where":
                    return total
                if name == "count_unknown_where":
                    return sum(outcome is None for outcome in outcomes)
                return None if unknown else total
            if isinstance(node, ast.UnaryOp):
                value = read(node.operand)
                return None if value is None else (-value if isinstance(node.op, ast.USub) else value)
            left, right = read(node.left), read(node.right)
            if left is None or right is None:
                return None
            if not isinstance(left, (int, float, Decimal)) or not isinstance(right, (int, float, Decimal)) or isinstance(left, bool) or isinstance(right, bool):
                raise QueryError("arithmetic_requires_numbers")
            if isinstance(node.op, (ast.Div, ast.Mod)) and right == 0:
                return None
            if isinstance(left, Decimal) or isinstance(right, Decimal):
                left = Decimal(str(left)) if isinstance(left, float) else left
                right = Decimal(str(right)) if isinstance(right, float) else right
            fn = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
                  ast.Div: operator.truediv, ast.Mod: operator.mod}[type(node.op)]
            return fn(left, right)

        value = read(self.tree)
        if self.budget:
            # Retain context identity alongside the value: child ids cannot be reused.
            self.budget.cache[cache_key] = (value, record, context)
        return value


def metric_value(value, name):
    """Extract exact metrics from a retained mapping or raw Nagios perf_data string."""
    if isinstance(value, dict):
        metric = value.get(name)
        if isinstance(metric, dict):
            metric = metric.get("value", metric.get("decimal"))
        if metric is None:
            return None
        try:
            result = Decimal(str(metric))
            return result if result.is_finite() else None
        except InvalidOperation as exc:
            raise QueryError("metric_requires_numeric_value") from exc
    if isinstance(value, str):
        from .metrics import parse_metrics
        try:
            return parse_metrics(value)[name].value
        except KeyError:
            return None
        except ValueError as exc:
            raise QueryError(f"ambiguous_metric: {name}") from exc
    raise QueryError("perf_requires_mapping_or_perf_data")


def literal_value(text, value_type, op):
    """Preserve string identifiers and coerce numeric/boolean operands by declared type."""
    if value_type.startswith("list[") and op in {">=", "<", "<=", ">"}:
        value_type = value_type[5:-1]
    string_op = op in {"~", "~~", "!~", "!~~", "=~", "!=~", "contains", "icontains", "in_cidr", "!in_cidr"} and value_type != "int"
    if text.startswith('"'):
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise QueryError("invalid_literal") from exc
        if not isinstance(value, str) or (not string_op and value_type in {"int", "float", "decimal", "bool"}):
            raise QueryError("filter_value_type_mismatch")
        return value
    if not string_op and value_type in {"int", "float", "decimal", "bool"}:
        try:
            value = json.loads(text, parse_float=Decimal)
        except ValueError as exc:
            raise QueryError("filter_value_type_mismatch") from exc
        if value_type == "bool":
            valid = type(value) is bool
        else:
            valid = type(value) in {int, float, Decimal} and (value_type != "int" or type(value) is int)
            if isinstance(value, (float, Decimal)):
                valid = valid and Decimal(str(value)).is_finite()
        if not valid:
            raise QueryError("filter_value_type_mismatch")
        return value
    return text


def condition(text, schema, kind, budget=None):
    """Parse complete operator tokens so =~ can never silently become =."""
    # Operators inside quoted collection predicates or arithmetic calls are not
    # the outer comparison. Tokenize only at the expression's top level.
    text = text.strip()
    tokens = [token for token in split_top(text, None, spans=True) if token[0]]
    operators = {"!in_cidr", "in_cidr", "icontains", "contains", "!exists", "exists",
                 "!=~", "!~~", "!~", "=~", "~~", "!>=", "!<=", "!>", "!<",
                 ">=", "<=", "!=", "=", ">", "<", "~"}
    index = next((i for i, token in enumerate(tokens) if token[0] in operators), None)
    if index is None or index == 0:
        raise QueryError("invalid_filter: separate a supported operator with spaces")
    op, start, end = tokens[index]
    path, literal = text[:start].rstrip(), text[end:].lstrip()
    op = {"!>": "<=", "!<": ">=", "!>=": "<", "!<=": ">"}.get(op, op)
    literal = literal or ""
    expression = Expression(path, schema, kind, budget)
    if op in {"exists", "!exists"}:
        if literal:
            raise QueryError("exists_has_no_value")
        def predicate(record, owner):
            """Keep an existence check's measured operand available to provenance."""
            return (expression.value(record, owner) is not None) == (op == "exists")
        predicate.index_spec = ("leaf", expression, op, None)
        predicate.observation_paths = expression.observation_paths
        return predicate
    bit_operator = expression.value_type == "int" and op in {"~", "~~", "!~", "!~~", "=~", "!=~"}
    if expression.value_type in {"float", "decimal", "bool"} and op in {"~", "~~", "!~", "!~~", "=~", "!=~"}:
        raise QueryError("operator_unavailable_for_numeric_type")
    if expression.value_type.startswith("map[") or expression.value_type in schema.kinds:
        raise QueryError("filter_requires_scalar_or_list: traverse records or use collection functions")
    expected = literal_value(literal, expression.value_type, op)
    pattern, network = None, None
    if op in {"~", "~~", "!~", "!~~"} and not bit_operator:
        try:
            pattern = regex.compile(expected, regex.IGNORECASE if op in {"~~", "!~~"} else 0)
        except regex.error as exc:
            raise QueryError(f"invalid_regex: {exc}") from exc
    if op in {"in_cidr", "!in_cidr"}:
        try:
            network = ipaddress.ip_network(expected, strict=False)
        except ValueError as exc:
            raise QueryError("invalid_cidr") from exc

    def compare(record, owner):
        """Keep unknown values unknown and impose the configured regex deadline."""
        value = expression.value(record, owner)
        if value is None:
            return None
        if bit_operator:
            common = value & expected
            matched = common == expected if op in {"~", "!~"} else common == value if op in {"=~", "!=~"} else common != 0
            return not matched if op.startswith("!") else matched
        if pattern is not None:
            try:
                items = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
                matched = False
                for item in items:
                    if budget:
                        budget.check()
                    matched |= pattern.search(str(item), timeout=budget.limits.regex_timeout_seconds if budget else None) is not None
            except TimeoutError as exc:
                raise QueryError("regex_timeout") from exc
            return not matched if op.startswith("!") else matched
        if network is not None:
            try:
                address = ipaddress.ip_interface(str(value)).ip if "/" in str(value) else ipaddress.ip_address(str(value))
            except ValueError:
                return None
            matched = address.version == network.version and address in network
            return not matched if op.startswith("!") else matched
        if op in {"=~", "!=~", "contains", "icontains"}:
            left, right = str(value), str(expected)
            if op != "contains":
                left, right = left.casefold(), right.casefold()
            matched = right in left if op in {"contains", "icontains"} else left == right
            return not matched if op == "!=~" else matched
        if isinstance(value, (list, tuple, set, frozenset)):
            if op in {"=", "!="} and expected == "":
                return (len(value) == 0) == (op == "=")
            if op in {">=", "<"}:
                matched = expected in value
                return matched if op == ">=" else not matched
            if op in {"<=", ">"}:
                matched = any(str(item).casefold() == str(expected).casefold() for item in value)
                return matched if op == "<=" else not matched
            raise QueryError("unsupported_collection_comparison: use membership or collection functions")
        try:
            return {"=": operator.eq, "!=": operator.ne, ">": operator.gt,
                    ">=": operator.ge, "<": operator.lt, "<=": operator.le}[op](value, expected)
        except TypeError as exc:
            raise QueryError("filter_value_type_mismatch") from exc

    compare.index_spec = ("leaf", expression, op, expected)
    compare.observation_paths = expression.observation_paths
    return compare


