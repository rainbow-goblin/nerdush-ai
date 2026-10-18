"""Parse the documented read-only Cypher subset without evaluating Python code.

The lexer preserves quoted names and literals. A Pratt expression parser and
explicit clause parser produce immutable syntax trees shared by validation,
dependency planning, indexed access and execution. Unsupported syntax fails at
its original offset; it is never rewritten into an approximate query.
"""
from __future__ import annotations

import ast
import math
import re
from dataclasses import dataclass

from .query_common import QueryError


@dataclass(frozen=True)
class Expr:
    """One expression node; value stores names/operators and args stores children."""
    op: str
    args: tuple = ()
    value: object = None


@dataclass(frozen=True)
class NodePattern:
    """An optional variable, label constraints and property equality constraints."""
    name: str | None
    labels: tuple[str, ...]
    properties: tuple[tuple[str, Expr], ...]


@dataclass(frozen=True)
class RelPattern:
    """Relationship type alternatives, direction and explicit path length bounds."""
    name: str | None
    types: tuple[str, ...]
    direction: str
    minimum: int = 1
    maximum: int | None = 1
    properties: tuple[tuple[str, Expr], ...] = ()
    variable: bool = False


@dataclass(frozen=True)
class Pattern:
    """An ordered sequence of nodes and relationships, optionally bound as a path."""
    name: str | None
    nodes: tuple[NodePattern, ...]
    relationships: tuple[RelPattern, ...]


@dataclass(frozen=True)
class Clause:
    """A pipeline operation with clause-specific immutable data."""
    kind: str
    data: object


@dataclass(frozen=True)
class Query:
    """One or more UNION branches; all flags describe joins after each branch."""
    branches: tuple[tuple[Clause, ...], ...]
    union_all: tuple[bool, ...] = ()


_TOKEN = re.compile(
    r"(?P<SPACE>\s+)|(?P<COMMENT>//[^\n]*|/\*[\s\S]*?\*/)|"
    r"(?P<STRING>'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\")|"
    r"(?P<QUOTED>`(?:``|[^`])*`)|(?P<PARAM>\$[A-Za-z_][A-Za-z0-9_]*)|"
    r"(?P<NUMBER>(?:\d+\.\d+(?!\.)|\d+)(?:[eE][+-]?\d+)?)|"
    r"(?P<ID>[A-Za-z_][A-Za-z0-9_]*)|"
    r"(?P<SYMBOL><>|!=|<=|>=|=~|->|<-|\.\.|[(){}\[\],.:;+*/%|=<>^\-])"
)
_CLAUSES = {"MATCH", "OPTIONAL", "WHERE", "WITH", "RETURN", "UNWIND", "CALL", "UNION"}
_PRECEDENCE = {"OR": 1, "XOR": 2, "AND": 3, "=": 4, "<>": 4, "!=": 4,
               "<": 4, "<=": 4, ">": 4, ">=": 4, "=~": 4, "IN": 4,
               "CONTAINS": 4, "STARTS WITH": 4, "ENDS WITH": 4, "IS NULL": 4,
               "IS NOT NULL": 4, "+": 5, "-": 5, "*": 6, "/": 6, "%": 6, "^": 7}
AGGREGATES = frozenset({"count", "sum", "avg", "min", "max", "collect", "stdev", "stdevp", "percentilecont", "percentiledisc"})


def walk(expression):
    """Yield every expression descendant, including named map/projection entries."""
    if isinstance(expression, Expr):
        yield expression
        for arg in expression.args:
            yield from walk(arg)
    elif isinstance(expression, (tuple, list)):
        for item in expression:
            yield from walk(item)


def aggregated(expression):
    """Detect aggregate calls even when arithmetic wraps their result."""
    return any(node.op in {"call", "aggregate"} and str(node.value).lower() in AGGREGATES for node in walk(expression))


class Parser:
    """Keep lexical position and expression bounds local to one request."""

    def __init__(self, text, limits):
        """Tokenize the complete request, rejecting malformed or oversized input."""
        if not isinstance(text, str) or not text.strip():
            raise QueryError("cypher_query_required")
        if len(text.encode()) > limits.max_query_bytes:
            raise QueryError("query_bytes_limit")
        self.text, self.limits, self.tokens, self.index, self.depth = text, limits, [], 0, 0
        position = 0
        while position < len(text):
            match = _TOKEN.match(text, position)
            if match is None:
                raise QueryError(f"cypher_syntax_error at {position}: unexpected character")
            if match.lastgroup not in {"SPACE", "COMMENT"}:
                kind, value = match.lastgroup, match.group()
                if kind == "QUOTED":
                    value = value[1:-1].replace("``", "`")
                self.tokens.append((kind, value, position))
            position = match.end()
        self.tokens.append(("EOF", "", len(text)))

    def peek(self, value=None, offset=0):
        """Inspect punctuation/keywords without treating a quoted string as syntax."""
        kind, token, _ = self.tokens[min(self.index + offset, len(self.tokens) - 1)]
        return (token.upper() if kind == "ID" else token) if value is None else (
            kind not in {"STRING", "QUOTED", "PARAM"} and token.upper() == value.upper())

    def take(self, value=None):
        """Consume one token, optionally checking its exact syntactic role."""
        if value is not None and not self.peek(value):
            self.fail(f"expected {value}")
        token = self.tokens[self.index]
        self.index += 1
        return token

    def accept(self, value):
        """Consume an optional keyword or punctuation token."""
        if self.peek(value):
            self.take()
            return True
        return False

    def name(self):
        """Read an identifier or backtick-quoted identifier, never a string literal."""
        token = self.take()
        if token[0] not in {"ID", "QUOTED"}:
            self.fail("identifier required")
        return token[1]

    def fail(self, reason):
        """Report the original query offset without source data or stack traces."""
        raise QueryError(f"cypher_syntax_error at {self.tokens[min(self.index, len(self.tokens)-1)][2]}: {reason}")

    def query(self, nested=False):
        """Parse branches; require a RETURN or a standalone named procedure."""
        branches, unions = [], []
        while True:
            clauses = []
            while self.peek() not in {"", ";", "}", "UNION"}:
                kind = self.peek()
                if kind in {"MATCH", "OPTIONAL"}:
                    optional = self.accept("OPTIONAL")
                    self.take("MATCH")
                    patterns = [self.pattern()]
                    while self.accept(","):
                        patterns.append(self.pattern())
                    predicate = self.expr() if self.accept("WHERE") else None
                    clauses.append(Clause("optional" if optional else "match", (tuple(patterns), predicate)))
                elif kind == "UNWIND":
                    self.take()
                    value = self.expr()
                    self.take("AS")
                    clauses.append(Clause("unwind", (value, self.name())))
                    # This read-only extension has exactly the semantics of
                    # UNWIND ... AS item WITH * WHERE predicate. Keep all bound
                    # variables and the actual predicate in the common AST.
                    if self.accept("WHERE"):
                        clauses.append(Clause("with", (((Expr("star"), "*"),), False, (), None, None, self.expr())))
                elif kind in {"RETURN", "WITH"}:
                    self.take()
                    distinct = self.accept("DISTINCT")
                    projections = []
                    while True:
                        start = self.index
                        value = Expr("star") if self.accept("*") else self.expr()
                        end = self.tokens[self.index][2]
                        label = self.name() if self.accept("AS") else self.text[self.tokens[start][2]:end].strip()
                        projections.append((value, label))
                        if not self.accept(","):
                            break
                    order, skip, limit, predicate = [], None, None, None
                    # WITH may filter before or after its ordering modifiers.
                    while self.peek() in {"WHERE", "ORDER", "SKIP", "LIMIT"}:
                        modifier = self.take()[1].upper()
                        if modifier == "WHERE":
                            if kind != "WITH" or predicate is not None:
                                self.fail("WHERE is available once after WITH")
                            predicate = self.expr()
                        elif modifier == "ORDER":
                            if order:
                                self.fail("duplicate ORDER BY")
                            self.take("BY")
                            while True:
                                value = self.expr()
                                descending = self.accept("DESC") or self.accept("DESCENDING")
                                if not descending:
                                    self.accept("ASC") or self.accept("ASCENDING")
                                order.append((value, descending))
                                if not self.accept(","):
                                    break
                        elif modifier == "SKIP":
                            if skip is not None:
                                self.fail("duplicate SKIP")
                            skip = self.expr()
                        else:
                            if limit is not None:
                                self.fail("duplicate LIMIT")
                            limit = self.expr()
                    clauses.append(Clause(kind.lower(), (tuple(projections), distinct, tuple(order), skip, limit, predicate)))
                    if kind == "RETURN" and self.peek() not in {"", ";", "}", "UNION"}:
                        self.fail("RETURN must terminate a query branch")
                elif kind == "CALL":
                    self.take()
                    if self.accept("{"):
                        query = self.query(nested=True)
                        self.take("}")
                        clauses.append(Clause("subquery", query))
                    else:
                        name = self.name()
                        while self.accept("."):
                            name += "." + self.name()
                        self.take("(")
                        args = self.arguments(")")
                        yields = []
                        if self.accept("YIELD"):
                            while True:
                                source = "*" if self.accept("*") else self.name()
                                alias = self.name() if self.accept("AS") else source
                                yields.append((source, alias))
                                if not self.accept(","):
                                    break
                        predicate = self.expr() if self.accept("WHERE") else None
                        clauses.append(Clause("call", (name, args, tuple(yields), predicate)))
                else:
                    self.fail(f"unsupported read-only clause {kind}")
            if not clauses or (clauses[-1].kind != "return" and not (len(clauses) == 1 and clauses[0].kind == "call")):
                self.fail("finish with RETURN or a standalone CALL")
            branches.append(tuple(clauses))
            if not self.accept("UNION"):
                break
            unions.append(self.accept("ALL"))
        if not nested:
            self.accept(";")
            if self.tokens[self.index][0] != "EOF":
                self.fail("one Cypher query per call; no trailing statements")
        return Query(tuple(branches), tuple(unions))

    def node_pattern(self):
        """Read one node including literal or parameterized equality properties."""
        self.take("(")
        name = self.name() if self.tokens[self.index][0] in {"ID", "QUOTED"} else None
        labels = []
        while self.accept(":"):
            labels.append(self.name())
        properties = self.map_entries() if self.peek("{") else ()
        self.take(")")
        return NodePattern(name, tuple(labels), properties)

    def pattern(self):
        """Read a fixed or variable-length path without inventing relationship types."""
        name = None
        if self.tokens[self.index][0] in {"ID", "QUOTED"} and self.peek("=", 1):
            name = self.name()
            self.take("=")
        nodes, relationships = [self.node_pattern()], []
        while self.peek() in {"-", "<-"}:
            incoming = self.accept("<-")
            if not incoming:
                self.take("-")
            rel_name, types, props, variable, minimum, maximum = None, [], (), False, 1, 1
            if self.accept("["):
                if self.tokens[self.index][0] in {"ID", "QUOTED"}:
                    rel_name = self.name()
                if self.accept(":"):
                    types.append(self.name())
                    while self.accept("|"):
                        self.accept(":")
                        types.append(self.name())
                if self.accept("*"):
                    variable, minimum, maximum = True, 1, None
                    if self.tokens[self.index][0] == "NUMBER":
                        minimum = int(self.take()[1])
                        maximum = minimum
                    if self.accept(".."):
                        maximum = int(self.take()[1]) if self.tokens[self.index][0] == "NUMBER" else None
                if self.peek("{"):
                    props = self.map_entries()
                self.take("]")
            outgoing = self.accept("->")
            if not outgoing:
                self.take("-")
            if incoming and outgoing:
                self.fail("relationship cannot point both ways")
            relationships.append(RelPattern(rel_name, tuple(types), "in" if incoming else "out" if outgoing else "both",
                                            minimum, maximum, props, variable))
            nodes.append(self.node_pattern())
        return Pattern(name, tuple(nodes), tuple(relationships))

    def arguments(self, close):
        """Read comma-separated expressions until the already opened delimiter closes."""
        values = []
        if not self.accept(close):
            while True:
                values.append(self.expr())
                if not self.accept(","):
                    self.take(close)
                    break
        return tuple(values)

    def map_entries(self):
        """Read explicitly named map keys without treating them as variables."""
        self.take("{")
        entries = []
        if not self.accept("}"):
            while True:
                key = ast.literal_eval(self.take()[1]) if self.tokens[self.index][0] == "STRING" else self.name()
                self.take(":")
                entries.append((key, self.expr()))
                if not self.accept(","):
                    self.take("}")
                    break
        if len({key for key, _ in entries}) != len(entries):
            self.fail("duplicate map key")
        return tuple(entries)

    def expr(self, minimum=0):
        """Parse expressions with Cypher precedence and explicit variable binders."""
        self.depth += 1
        if self.depth > self.limits.max_expression_nodes:
            raise QueryError("expression_depth_limit")
        try:
            token = self.take()
            kind, value, _ = token
            upper = value.upper() if kind == "ID" else value
            if kind == "STRING":
                try:
                    left = Expr("literal", value=ast.literal_eval(value))
                except (ValueError, SyntaxError) as exc:
                    raise QueryError("invalid_string_literal") from exc
            elif kind == "NUMBER":
                number = float(value) if any(c in value for c in ".eE") else int(value)
                if isinstance(number, float) and not math.isfinite(number):
                    raise QueryError("nonfinite_number_literal")
                left = Expr("literal", value=number)
            elif kind == "PARAM":
                left = Expr("parameter", value=value[1:])
            elif upper in {"TRUE", "FALSE", "NULL"}:
                left = Expr("literal", value={"TRUE": True, "FALSE": False, "NULL": None}[upper])
            elif upper in {"NOT", "+", "-"}:
                left = Expr("unary", (self.expr(4 if upper == "NOT" else 8),), upper)
            elif upper == "CASE":
                base = None if self.peek("WHEN") else self.expr()
                choices = []
                while self.accept("WHEN"):
                    condition = self.expr()
                    self.take("THEN")
                    choices.append((condition, self.expr()))
                otherwise = self.expr() if self.accept("ELSE") else Expr("literal")
                self.take("END")
                if not choices:
                    self.fail("CASE requires WHEN")
                left = Expr("case", (base, tuple(choices), otherwise))
            elif upper == "EXISTS" and self.accept("{"):
                # EXISTS accepts a MATCH-only body as well as an explicit RETURN.
                start = self.index
                level, end = 1, start
                while end < len(self.tokens):
                    text = self.tokens[end][1]
                    level += (text == "{") - (text == "}")
                    if level == 0:
                        break
                    end += 1
                if end >= len(self.tokens):
                    self.fail("unclosed EXISTS")
                text = self.text[self.tokens[start][2]:self.tokens[end][2]]
                if not any(t[0] == "ID" and t[1].upper() == "RETURN" for t in self.tokens[start:end]):
                    text += " RETURN 1 AS present"
                left = Expr("exists", value=Parser(text, self.limits).query())
                self.index = end
                self.take("}")
            elif upper == "(":
                left = self.expr()
                self.take(")")
            elif upper == "{":
                self.index -= 1
                left = Expr("map", self.map_entries())
            elif upper == "[":
                if self.tokens[self.index][0] in {"ID", "QUOTED"} and self.peek("IN", 1):
                    name = self.name()
                    self.take("IN")
                    collection = self.expr()
                    predicate = self.expr() if self.accept("WHERE") else None
                    projection = self.expr() if self.accept("|") else Expr("variable", value=name)
                    self.take("]")
                    left = Expr("comprehension", (collection, predicate, projection), name)
                else:
                    left = Expr("list", self.arguments("]"))
            elif kind in {"ID", "QUOTED"}:
                parts = [value]
                while self.peek(".") and self.tokens[self.index + 1][0] in {"ID", "QUOTED"}:
                    self.take()
                    parts.append(self.name())
                if self.accept("("):
                    function = ".".join(parts)
                    if function.lower() in {"any", "all", "none", "single"}:
                        name = self.name()
                        self.take("IN")
                        collection = self.expr()
                        self.take("WHERE")
                        predicate = self.expr()
                        self.take(")")
                        left = Expr("quantifier", (collection, predicate), (function.lower(), name))
                    elif function.lower() == "reduce":
                        accumulator = self.name()
                        self.take("=")
                        initial = self.expr()
                        self.take(",")
                        name = self.name()
                        self.take("IN")
                        collection = self.expr()
                        self.take("|")
                        body = self.expr()
                        self.take(")")
                        left = Expr("reduce", (initial, collection, body), (accumulator, name))
                    else:
                        distinct = self.accept("DISTINCT")
                        if self.accept("*"):
                            self.take(")")
                            args = (Expr("star"),)
                        else:
                            args = self.arguments(")")
                        left = Expr("aggregate" if distinct else "call", args, function)
                else:
                    left = Expr("variable", value=parts[0])
                    for part in parts[1:]:
                        left = Expr("property", (left,), part)
            else:
                self.fail("expression required")
            while True:
                if self.accept("."):
                    left = Expr("property", (left,), self.name())
                    continue
                if self.accept("["):
                    first = None if self.peek("..") else self.expr()
                    if self.accept(".."):
                        last = None if self.peek("]") else self.expr()
                        self.take("]")
                        left = Expr("slice", (left, first, last))
                    else:
                        self.take("]")
                        left = Expr("index", (left, first))
                    continue
                if self.accept("{"):
                    entries = []
                    while not self.accept("}"):
                        if self.accept("."):
                            key = "*" if self.accept("*") else self.name()
                            entries.append((key, None))
                        else:
                            key = self.name()
                            entries.append((key, self.expr() if self.accept(":") else Expr("variable", value=key)))
                        if not self.accept(","):
                            self.take("}")
                            break
                    left = Expr("projection", (left, tuple(entries)))
                    continue
                operator = self.peek()
                width = 1
                if operator in {"STARTS", "ENDS"} and self.peek("WITH", 1):
                    operator, width = operator + " WITH", 2
                elif operator == "IS":
                    width = 3 if self.peek("NOT", 1) else 2
                    if not self.peek("NULL", width - 1):
                        self.fail("IS supports NULL and NOT NULL")
                    operator = "IS NOT NULL" if width == 3 else "IS NULL"
                precedence = _PRECEDENCE.get(operator)
                if precedence is None or precedence < minimum:
                    break
                for _ in range(width):
                    self.take()
                left = Expr("unary", (left,), operator) if operator.startswith("IS ") else Expr(
                    "binary", (left, self.expr(precedence if operator == "^" else precedence + 1)), operator)
            return left
        finally:
            self.depth -= 1


def parse(text, limits):
    """Expose one parser entry point with no mutable global query state."""
    query = Parser(text, limits).query()
    from .cypher_runtime import expressions_in
    if sum(1 for expression in expressions_in(query) for _ in walk(expression)) > limits.max_expression_nodes:
        raise QueryError("expression_node_limit")
    return query
