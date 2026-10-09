"""Pure row/context operations and configured work bounds shared by LQL executors."""
from __future__ import annotations

import time
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal
from functools import cache
from typing import Any


class QueryError(ValueError):
    """An invalid query or explicit bound, never a silently truncated success."""


class WorkBudget:
    """Share the deadline, expression settings and memoized values within a query."""

    def __init__(self, limits):
        """Take all configurable limits from the application's query settings."""
        self.limits, self.started, self.cache = limits, time.monotonic(), {}

    def check(self):
        """Check the shared deadline without imposing a visited-object quota."""
        if time.monotonic() - self.started > self.limits.timeout_seconds:
            raise QueryError("query_timeout")


@dataclass(frozen=True, slots=True)
class OwnerContext:
    """Keep every enclosing record and original collection key."""
    host: Any
    key: Any = None
    parent: Any = None
    record: Any = None
    kind: str | None = None

    def child(self, value, key, *, kind=None):
        """Build an immutable child context without accessing Live properties."""
        host = value if (kind or type(value).__name__) in {"Host", "MonitoringTarget"} else self.host
        return OwnerContext(host, key, self, value, kind)

    def ancestor(self, alias):
        """Select the nearest enclosing record with the requested type name."""
        owner = self.parent
        while owner is not None:
            if (owner.kind or type(owner.record).__name__).lower() == alias:
                return owner
            owner = owner.parent
        return None


@cache
def record_fields(cls):
    """Cache immutable generated record declarations instead of reflecting per cell."""
    aliases = getattr(getattr(cls, "_FACTORY", None), "query_aliases", {}).get(cls.__name__, {})
    return frozenset(aliases) | frozenset(f.name for f in fields(cls))


def member(value, name):
    """Read declared fields and mapping keys, excluding virtual properties and methods."""
    if name.startswith("_"):
        raise QueryError("private_fields_unavailable")
    if value is None:
        return None
    if isinstance(value, OwnerContext):
        if name in {"parent", "key"}:
            return getattr(value, name)
        return member(value.record, name)
    if is_dataclass(value):
        name = getattr(type(value), "_ALIASES", {}).get(name, name)
        if name not in record_fields(type(value)):
            raise QueryError(f"unknown_static_field: {type(value).__name__}.{name}")
        return getattr(value, name)
    if isinstance(value, dict):
        return value.get(name)
    raise QueryError(f"field_requires_record: {name}")


def plain(value, *, guard=None, depth=0, max_depth=None):
    """Serialize declared values, retaining exact decimals and configured depth bounds."""
    if guard:
        guard()
    if max_depth is not None and depth > max_depth:
        raise QueryError("result_depth_limit: select narrower fields")

    def child(v):
        """Pass the same work guard into each nested value."""
        return plain(v, guard=guard, depth=depth + 1, max_depth=max_depth)

    if isinstance(value, OwnerContext):
        return child(value.record)
    if is_dataclass(value):
        return {f.name: child(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, dict):
        return {str(k): child(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [child(v) for v in value]
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    return value


def scalar_key(value, diagnostic="group_by_requires_scalar"):
    """Only accept stable scalar group and join keys."""
    if isinstance(value, (dict, list, tuple, set, frozenset)) or is_dataclass(value):
        raise QueryError(diagnostic)
    try:
        hash(value)
    except TypeError as exc:
        raise QueryError(diagnostic) from exc
    return value


def combine(group, conjunction):
    """Apply three-valued stack logic to filter or statistic predicates."""
    def predicate(record, owner):
        """Preserve unknown unless a decisive known outcome exists."""
        values = [f(record, owner) for f in group]
        decisive = not conjunction
        return decisive if decisive in values else None if None in values else not decisive
    predicate.index_spec = ("and" if conjunction else "or", tuple(group))
    predicate.observation_paths = tuple(sorted({path for item in group
                                               for path in getattr(item, "observation_paths", ())}))
    return predicate


def negate(previous):
    """Negate a predicate while retaining unknown outcomes."""
    def predicate(record, owner):
        """Evaluate the original predicate only once."""
        value = previous(record, owner)
        return None if value is None else not value
    predicate.index_spec = ("not", (previous,))
    predicate.observation_paths = getattr(previous, "observation_paths", ())
    return predicate


def group_count(text, size):
    """Validate the arity of a stack operation before reading records."""
    try:
        count = int(text)
    except ValueError as exc:
        raise QueryError("invalid_filter_group") from exc
    if not 1 <= count <= size:
        raise QueryError("invalid_filter_group")
    return count

