"""Compile the single topology2 query declaration into safe runtime metadata.

YAML contains no Python expressions or import paths. This module supplies a
small set of structural operations and scalar validators, while names, fields,
source roles, owner bindings and query policies come from queries.yml.
"""

from __future__ import annotations

import keyword
import re
from copy import deepcopy
from dataclasses import dataclass, field, make_dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

import yaml

from nerdush.prompts import load_prompt_file

from .metrics import PerformanceProperties
from .schema import Declaration, load_declaration

_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_ARGUMENT = re.compile(r"\$([A-Za-z][A-Za-z0-9_]*)")
_TYPES = {"int": int, "float": float, "bool": bool, **{
    name: str for name in ("str", "text", "iso8601", "mac", "ipv4", "ipv6", "ip", "cidr", "ip_network", "path", "url")
}}


@dataclass(frozen=True, slots=True)
class Query:
    """Structural query template; concrete requests are declared only in YAML."""

    table: str
    columns: tuple[str, ...]
    filters: tuple[str, ...] = ()
    filter_or: int | None = None
    order_by: tuple[str, ...] = ()
    limit: int | None = None


@dataclass(frozen=True, slots=True)
class Catalogue:
    """One validated catalogue and its immutable generated observation classes."""

    document: dict[str, Any]
    queries: dict[str, Query]
    collection: dict[str, dict[str, Any]]
    live: dict[str, dict[str, Any]]
    classes: dict[str, type]
    owners: dict[str, str]
    headers: dict[str, str]
    declaration: Declaration
    components: dict[str, dict[str, Any]]
    component_classes: dict[str, type]

    def binding(self, owner: Any) -> tuple[str, dict[str, Any]]:
        """Look up the live declaration for an owner's concrete record type."""
        name = self.owners.get(type(owner).__name__)
        if name is None:
            raise ValueError(f"no live declaration for {type(owner).__name__}")
        return name, self.live[name]

    def exposed(self, owner: Any, field_name: str) -> bool:
        """Determine whether a missing attribute is a declared live property."""
        name = self.owners.get(type(owner).__name__)
        spec = self.live.get(name, {}).get("fields", {}).get(field_name)
        if spec and spec.get("expose", True):
            return True
        return any(field_name in spec["fields"] for spec in self.components.values()
                   if any(t["kind"] == type(owner).__name__ for t in spec["targets"]))

    def decode(self, binding: str, row: dict[str, Any], *, observed_at: str | None = None) -> Any:
        """Project query columns, then validate the result through schema.yml."""
        spec = self.live[binding]
        values = {}
        shape = self.declaration.kinds[spec["record"]]["fields"]
        for name, rule in spec["fields"].items():
            if rule.get("generated") == "observation_time":
                values[name] = observed_at or datetime.now(UTC).isoformat()
                continue
            column = rule["column"]
            if column not in row:
                raise ValueError(f"live response lacks declared column {column}")
            value = row[column]
            if shape[name]["type"] == "float" and type(value) in {int, float}:
                value = float(value)
            values[name] = value
        violations = self.declaration.check_record(spec["record"], values)
        if violations:
            raise ValueError("; ".join(f"{v.path}: {v.reason}" for v in violations))
        return self.classes[binding](**values)

    def trace_values(self, observation: Any) -> dict[str, Any]:
        """Log only small metadata fields explicitly selected in queries.yml."""
        binding = next((name for name, cls in self.classes.items() if type(observation) is cls), None)
        return {name: getattr(observation, name) for name, rule in self.live.get(binding, {}).get("fields", {}).items()
                if rule.get("trace", False)}


def _identifier(value: Any) -> bool:
    """Reject executable-looking, private or invalid declaration identifiers."""
    return isinstance(value, str) and bool(_IDENTIFIER.fullmatch(value)) and not keyword.iskeyword(value)


def _mapping(value: Any, label: str) -> dict:
    """Fail early on malformed declaration shape instead of inventing defaults."""
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")  # noqa: TRY004 - invalid configuration value
    return value


def compile_catalogue(document: dict[str, Any], declaration: Declaration | None = None) -> Catalogue:
    """Validate references and generate typed live records from a full declaration."""
    declaration = declaration or default_query_schema()
    doc = deepcopy(_mapping(document, "catalogue"))
    if set(doc) - {"version", "protocol", "queries", "collection", "paths", "live", "components", "llm", "llm_prompt_file"}:
        raise ValueError("unknown query catalogue section")
    if doc.get("version") != 2:
        raise ValueError("unsupported topology2 query catalogue version")
    headers = _mapping(_mapping(doc.get("protocol"), "protocol").get("headers"), "protocol.headers")
    for name, value in headers.items():
        if not _identifier(name) or not isinstance(value, str) or "\n" in value or "\r" in value:
            raise ValueError("invalid protocol header")
        if "$" in value and value != "$timeout_seconds":
            raise ValueError("unsupported protocol header argument")
    # The transport parser supports only these framing/encoding mechanisms.
    if headers.get("OutputFormat") != "json" or headers.get("ResponseHeader") != "fixed16":
        raise ValueError("unsupported Livestatus response encoding or framing")
    queries = {}
    for name, spec in _mapping(doc.get("queries"), "queries").items():
        if not _identifier(name):
            raise ValueError("invalid query name")
        spec = _mapping(spec, name)
        if set(spec) - {"table", "columns", "filters", "filter_or", "order_by", "limit"}:
            raise ValueError(f"{name}: unknown query option")
        if not _identifier(spec.get("table")):
            raise ValueError(f"{name}: invalid table")
        if not isinstance(spec.get("columns"), list) or not spec["columns"]:
            raise ValueError(f"{name}: columns must be a nonempty list")
        if any(not _identifier(c) for c in spec["columns"]) or len(set(spec["columns"])) != len(spec["columns"]):
            raise ValueError(f"{name}: invalid or duplicate columns")
        for field_name in ("filters", "order_by"):
            if field_name in spec and (not isinstance(spec[field_name], list) or any(
                not isinstance(v, str) or "\n" in v or "\r" in v for v in spec[field_name]
            )):
                raise ValueError(f"{name}: invalid {field_name}")
        if "limit" in spec and (type(spec["limit"]) is not int or spec["limit"] < 1):
            raise ValueError(f"{name}: invalid limit")
        queries[name] = Query(
            table=str(spec["table"]), columns=tuple(spec["columns"]),
            filters=tuple(spec.get("filters", ())), filter_or=spec.get("filter_or"),
            order_by=tuple(spec.get("order_by", ())), limit=spec.get("limit"),
        )
    collection = _mapping(doc.get("collection"), "collection")
    if set(collection) != {"hosts", "services", "inventory"}:
        raise ValueError("collection must project the RawData hosts, services and inventory roles")
    for role, spec in collection.items():
        spec = _mapping(spec, f"collection.{role}")
        if not _identifier(role) or spec.get("query") not in queries:
            raise ValueError(f"{role}: unknown collection query")
        if set(spec) - {"query", "mode", "key", "payload", "required"}:
            raise ValueError(f"{role}: unknown collection option")
        query = queries[spec["query"]]
        if spec.get("mode") not in {"keyed", "grouped", "inventory"} or spec.get("key") not in query.columns:
            raise ValueError(f"{role}: invalid collection projection")
        if spec["mode"] == "inventory" and spec.get("payload") not in query.columns:
            raise ValueError(f"{role}: missing inventory payload column")
        if type(spec.get("required")) is not bool:
            raise ValueError(f"{role}: required must be a boolean")
    for path, spec in _mapping(doc.get("paths"), "paths").items():
        if spec.get("query") not in queries:
            raise ValueError(f"{path}: unknown path query")
        if "description" in spec:
            from .descriptions import validate_description
            record = "Host"
            for segment in path.split("."):
                record = declaration.kinds.get(record, {}).get("fields", {}).get(segment, {}).get("type")
            if record not in declaration.kinds:
                raise ValueError(f"{path}: description needs a declared record path")
            validate_description(spec["description"], declaration, record=record)
    live = _mapping(doc.get("live"), "live")
    owners, classes = {}, {}
    for name, spec in live.items():
        spec = _mapping(spec, f"live.{name}")
        if set(spec) - {"record", "query", "owners", "identity", "rows", "fresh", "fields"}:
            raise ValueError(f"{name}: unknown live option")
        if not _identifier(name) or not _identifier(spec.get("record")) or spec.get("query") not in queries:
            raise ValueError(f"{name}: invalid live record or query")
        query = queries[spec["query"]]
        if type(spec.get("rows")) is not int or spec["rows"] != 1 or spec.get("fresh") is not True:
            raise ValueError(f"{name}: invalid live cardinality or freshness")
        fields = _mapping(spec.get("fields"), f"{name}.fields")
        shape = declaration.kinds.get(spec["record"], {}).get("fields")
        if shape is None or set(fields) != set(shape):
            raise ValueError(f"{name}: query fields must match the declared response schema")
        for prop, definition in fields.items():
            definition = _mapping(definition, f"{name}.{prop}")
            if set(definition) - {"column", "generated", "expose", "trace"}:
                raise ValueError(f"{name}.{prop}: types and validity rules belong in schema.yml")
            scalar = shape[prop]["type"]
            if not _identifier(prop) or prop == "live" or scalar not in _TYPES:
                raise ValueError(f"{name}: invalid live field {prop}")
            if "generated" in definition:
                if definition["generated"] != "observation_time" or _TYPES[scalar] is not str or "column" in definition:
                    raise ValueError(f"{name}: unsupported generated field")
            elif definition.get("column") not in query.columns:
                raise ValueError(f"{name}.{prop}: undeclared result column")
            if "expose" in definition and type(definition["expose"]) is not bool:
                raise ValueError(f"{name}.{prop}: expose must be a boolean")
            if "trace" in definition and (type(definition["trace"]) is not bool
                    or scalar not in {"int", "float", "bool", "iso8601"}):
                raise ValueError(f"{name}.{prop}: trace must select scalar monitoring metadata")
        identity = _mapping(spec.get("identity"), f"{name}.identity")
        if not identity or any(c not in query.columns for c in identity):
            raise ValueError(f"{name}: invalid live identity columns")
        arguments = set(_ARGUMENT.findall(" ".join(query.filters)))
        if any(not isinstance(v, str) or not re.fullmatch(r"\$[A-Za-z][A-Za-z0-9_]*", v)
               or v[1:] not in arguments for v in identity.values()):
            raise ValueError(f"{name}: identity must reference query arguments")
        for owner, bindings in _mapping(spec.get("owners"), f"{name}.owners").items():
            bindings = _mapping(bindings, f"{name}.{owner}")
            static_fields = declaration.kinds.get(owner, {}).get("fields", {})
            if (not static_fields or not bindings or any(not isinstance(v, str) for v in bindings.values())
                    or set(fields).intersection(static_fields)
                    or any(v not in static_fields for v in bindings.values())):
                raise ValueError(f"{name}: live fields or bindings conflict with owner schema")
            if not _identifier(owner) or owner in owners or set(bindings) != arguments or any(
                not _identifier(v) for v in bindings.values()
            ):
                raise ValueError(f"{name}: invalid or duplicate owner binding")
            owners[owner] = name
        classes[name] = _observation_class(spec["record"], tuple(
            (prop, shape[prop]["type"]) for prop in fields
        ))
    from .components import validate_components
    components, component_classes = validate_components(doc.get("components", {}), declaration, _TYPES)
    return Catalogue(doc, queries, collection, live, classes, owners, dict(headers), declaration,
                     components, component_classes)


@cache
def default_catalogue() -> Catalogue:
    """Load the shipped single declaration once for standalone objects and readers."""
    return load_catalogue(Path(__file__).resolve().parents[2] / "topology_spec" / "queries.yml")


def load_catalogue(path: Path, declaration: Declaration | None = None) -> Catalogue:
    """Read and compile a selected queries.yml without executing YAML-supplied code."""
    declaration = declaration or load_declaration(path.with_name("schema.yml"))
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError("queries.yml is not valid YAML") from exc
    if isinstance(document, dict) and "llm_prompt_file" in document:
        reference = document["llm_prompt_file"]
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError("llm_prompt_file must be a file path")
        prompt_path = path.parent / reference
        with prompt_path.open(encoding="utf-8") as stream:
            policy = _mapping(yaml.safe_load(stream), "DuckDB prompt")
        metadata = _mapping(policy.get("tool"), "DuckDB prompt tool metadata")
        document["llm"] = {**metadata, "guide": load_prompt_file(prompt_path)}
    return compile_catalogue(document, declaration)


@cache
def default_query_schema() -> Declaration:
    """Read typed response declarations from schema.yml, never from query templates."""
    return load_declaration(Path(__file__).resolve().parents[2] / "topology_spec" / "schema.yml")


@cache
def _observation_class(name: str, fields: tuple[tuple[str, str], ...]) -> type:
    """Reuse a record type for identical schema shapes across compiled readers."""
    return make_dataclass(name, [
        (prop, _TYPES[scalar] | None, field(default=None)) for prop, scalar in fields
    ], bases=(PerformanceProperties,) if any(p == "perf_data" for p, _ in fields) else (),
       frozen=True, slots=True, kw_only=True)
