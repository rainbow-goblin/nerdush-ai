"""Generation-resident DuckDB relations and isolated read-only query cursors.

SQL never calls monitoring or Python object methods. Static and TTL Live tables
are prepared outside foreground plans and published as one retained generation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime
from decimal import Decimal
from threading import Event, Timer
from typing import Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field

from nerdush.agent.progress import progress_operation
from nerdush.observability import current_request_id

from .components import bind_components, observe_component
from .livestatus import LivestatusError
from .metrics import LiveSource, MetricSet
from .query_schema import QuerySchema, collection_type

logger = logging.getLogger(__name__)


class QueryError(ValueError):
    """An invalid plan or exhausted execution budget; no partial rows returned."""


class SqlStatement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sql: str = Field(min_length=1)
    parameters: list[Any] = Field(default_factory=list)


class SqlPlan(SqlStatement):
    operation: Literal["query"] = "query"
    live: SqlStatement | None = None
    summaries: dict[str, SqlStatement] = Field(default_factory=dict)
    page_size: int | None = Field(default=None, ge=1)


def identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def relation_name(kind: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", kind).lower()


def plain(value: Any) -> Any:
    """Serialize exact digits, compound keys and every metric occurrence."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise QueryError("non_finite_decimal")
        return str(value)
    if isinstance(value, MetricSet):
        return {
            "raw": value.raw,
            "observations": plain(value.observations),
            "issues": plain(value.issues),
        }
    if is_dataclass(value):
        return {
            ("class" if field.name == "cls" else field.name): plain(
                getattr(value, field.name)
            )
            for field in fields(value)
        }
    if isinstance(value, Mapping):
        return {
            (
                json.dumps(key, ensure_ascii=False) if not isinstance(key, str) else key
            ): plain(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [
            plain(item) for item in (sorted(value) if isinstance(value, set) else value)
        ]
    return value


def output(value: Any) -> Any:
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    if isinstance(value, dict):
        return {key: output(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [output(item) for item in value]
    return value


class SqlExecution:
    """One pinned generation, one isolated cursor and one bounded read-only plan."""

    def __init__(self, snapshot, reader, limits, *, live_enabled: bool, projection=None):
        initialization_started = time.perf_counter()
        self.snapshot, self.reader, self.limits = snapshot, reader, limits
        self.live_enabled = live_enabled
        self.projection = projection
        self.cached_live = False
        self.schema = QuerySchema(reader.catalogue)
        self.static = reader.catalogue.declaration.kinds
        self.live_records = {binding["record"] for binding in self.schema.bindings}
        self.owners: dict[str, Any] = {}
        self.rows: dict[str, list[dict]] = defaultdict(list)
        self.refs: dict[int, str] = {}
        self.states: list[dict] = []
        self.observations: dict[str, tuple[str, Any, str, str | None]] = {}
        self.provenance: list[dict] = []
        self.issues: list[dict] = []
        self.reads = 0
        self.run_paths = defaultdict(list)
        for run in snapshot.runs.values():
            if run.path:
                self.run_paths[run.asset].append(run)
        self.loaded: set[str] = set()
        self.cancelled = Event()
        self.started = time.monotonic()
        self.connection = projection.connection.cursor() if projection else duckdb.connect(
            ":memory:",
            config={
                "enable_external_access": "false",
                "autoload_known_extensions": "false",
                "autoinstall_known_extensions": "false",
                "allow_unsigned_extensions": "false",
                "threads": str(limits.sql_threads),
                "memory_limit": f"{limits.sql_memory_mb}MB",
                "temp_directory": "",
            },
        )
        if not projection:
            self.connection.execute("SET lock_configuration = true")
        self.timer = Timer(limits.timeout_seconds, self.interrupt)
        self.timer.start()
        self.relations = {
            relation_name(kind): kind
            for kind in self.static
            if kind not in {"Snapshot", "AssetSet"} and kind not in self.live_records
        }
        self.relations["graph"] = "Snapshot"
        self.live_relations = {
            relation_name(binding["record"]): binding["record"]
            for binding in self.schema.bindings
        }
        self.root_relations = dict(self.schema.roots)
        self.decimal_scale = 0
        self.decimal_integer_digits = 1
        if projection:
            self.owners = projection.owners
            self.refs = projection.refs
            self.loaded = set(projection.loaded)
        self.stage("initialize", initialization_started)

    def stage(self, name, started, **metadata):
        """Trace duration and counts without logging SQL, parameter values or graph data."""
        logger.info(
            "TOPOLOGY2_SQL_STAGE %s",
            json.dumps(
                {
                    "request_id": current_request_id(),
                    "stage": name,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                    **metadata,
                }
            ),
        )

    def check(self):
        if (
            self.cancelled.is_set()
            or time.monotonic() - self.started >= self.limits.timeout_seconds
        ):
            raise QueryError("query_timeout_or_cancelled")

    def interrupt(self):
        self.cancelled.set()
        self.connection.interrupt()

    def close(self):
        self.timer.cancel()
        self.timer.join()
        self.connection.close()

    def index(self):
        """Index references only for this query; never attach them to graph objects."""
        started = time.perf_counter()

        def walk(value, kind, ref, parent=None, host=None, key=None, depth=0):
            self.check()
            if value is None or kind not in self.static or collection_type(kind):
                return
            if depth > self.limits.max_depth:
                raise QueryError("graph_depth_limit")
            if len(self.owners) >= self.limits.max_graph_objects:
                raise QueryError("graph_object_limit")
            if id(value) in self.refs:
                # A graph record can have more than one static parent; preserve its
                # canonical reference, and retain all relationships in nested data.
                return
            self.refs[id(value)] = ref
            self.owners[ref] = value
            if kind in {"Host", "MonitoringTarget"}:
                host = ref
            self.rows[kind].append(
                {
                    "ref": ref,
                    "parent_ref": parent,
                    "host_ref": host,
                    "key": plain(key),
                    "owner": value,
                }
            )
            for name, rule in self.static[kind]["fields"].items():
                item = getattr(
                    value, "cls" if kind == "Controller" and name == "class" else name
                )
                child = ref + "/" + name
                self.states.append(self.static_state(ref, name, item, host))
                collection = collection_type(rule["type"])
                if collection and item is not None:
                    _, inner = collection
                    iterator = (
                        item.items() if isinstance(item, Mapping) else enumerate(item)
                    )
                    for item_key, element in iterator:
                        encoded = (
                            str(item_key)
                            if isinstance(item_key, (str, int))
                            else json.dumps(plain(item_key), ensure_ascii=False)
                        )
                        walk(
                            element,
                            inner,
                            child + "/" + encoded.replace("~", "~0").replace("/", "~1"),
                            ref,
                            host,
                            item_key,
                            depth + 1,
                        )
                else:
                    walk(item, rule["type"], child, ref, host, name, depth + 1)

        walk(self.snapshot, "Snapshot", "graph")
        self.stage("index", started, graph_objects=len(self.owners))

    def static_state(self, ref, field, value, host_ref):
        """Preserve collector outcomes without treating every None as absence."""
        owner = self.owners.get(host_ref)
        path = ".".join(ref[len(host_ref or ref) :].strip("/").split("/") + [field])
        applicable = [
            run
            for run in self.run_paths.get(getattr(owner, "asset", None), ())
            if path == run.path or path.startswith(run.path + ".")
        ]
        run = max(applicable, key=lambda item: len(item.path)) if applicable else None
        missing = value is None or (
            isinstance(value, (Mapping, list, tuple)) and not value
        )
        state = "not_collected" if value is None else "present"
        reason = "static graph has no recorded value" if value is None else None
        if run and missing:
            if run.state in {"absent", "not_applicable", "failed"}:
                state, reason = run.state, run.reason
            elif run.state == "ok" and value is None:
                state, reason = (
                    "absent",
                    "successful branch collection recorded no value",
                )
        return {
            "ref": ref,
            "field": field,
            "data_state": state,
            "reason": reason,
            "collection_state": run.state if run else None,
            "source_ref": json.dumps([run.asset, run.function]) if run else None,
            "observed_at": run.observed_at if run else None,
            "attempted_at": run.attempted_at if run else None,
            "value_retained": bool(
                run and run.state in {"failed", "partial", "absent"} and not missing
            ),
        }

    def sql_type(self, kind: str, trail=()) -> str:
        collection = collection_type(kind)
        if collection:
            shape, inner = collection
            element = self.sql_type(inner, trail)
            return f"MAP(VARCHAR, {element})" if shape == "map" else f"{element}[]"
        if kind in self.schema.kinds:
            if kind in trail:
                return "JSON"  # Recursive descendants also have ordinary typed rows.
            declared = (
                self.schema.kinds[kind]["fields"]
                if kind in self.live_records
                else self.static.get(kind, self.schema.kinds[kind])["fields"]
            )
            properties = (
                [("ref", "VARCHAR")]
                if kind in self.static and kind not in self.live_records
                else []
            )
            properties.extend(
                (name, self.sql_type(rule["type"], (*trail, kind)))
                for name, rule in declared.items()
            )
            return (
                "STRUCT("
                + ",".join(
                    f"{identifier(name)} {sql_type}" for name, sql_type in properties
                )
                + ")"
            )
        if kind == "AssetSet":
            return "VARCHAR[]"
        return {
            "int": "BIGINT",
            "float": "DOUBLE",
            "decimal": f"DECIMAL(38,{self.decimal_scale})",
            "bool": "BOOLEAN",
        }.get(kind, "VARCHAR")

    def convert(self, value, kind, trail=()):
        if value is None:
            return None
        collection = collection_type(kind)
        if collection:
            shape, inner = collection
            if shape == "map":
                return {
                    str(key)
                    if isinstance(key, str)
                    else json.dumps(plain(key), ensure_ascii=False): self.convert(
                        item, inner, trail
                    )
                    for key, item in value.items()
                }
            return [
                self.convert(item, inner, trail)
                for item in (sorted(value) if isinstance(value, set) else value)
            ]
        if kind in self.schema.kinds:
            if kind in trail:
                return plain(value)
            declared = (
                self.schema.kinds[kind]["fields"]
                if kind in self.live_records
                else self.static.get(kind, self.schema.kinds[kind])["fields"]
            )
            result = (
                {"ref": self.refs.get(id(value))}
                if kind in self.static and kind not in self.live_records
                else {}
            )
            for name, rule in declared.items():
                if isinstance(value, MetricSet) and name == "observations":
                    item = value.observations
                else:
                    item = getattr(
                        value,
                        "cls" if kind == "Controller" and name == "class" else name,
                    )
                result[name] = self.convert(item, rule["type"], (*trail, kind))
            return result
        return plain(value)

    def table(self, name, columns, rows):
        self.check()
        relation_type = (
            "STRUCT("
            + ",".join(
                f"{identifier(column)} {sql_type}"
                for column, sql_type in columns.items()
            )
            + ")[]"
        )
        self.connection.execute(
            f"CREATE {'TEMP ' if self.projection else ''}TABLE {identifier(name)} ("
            + ",".join(
                f"{identifier(column)} {sql_type}"
                for column, sql_type in columns.items()
            )
            + ")"
        )
        # Vectorized JSON decoding is substantially faster than one INSERT per
        # object. Bounded batches avoid the previous whole-graph JSON peak.
        max_rows = self.limits.sql_ingest_batch_rows
        max_bytes = self.limits.sql_ingest_batch_bytes
        relation_json = json.dumps(relation_type)
        offset = 0
        while offset < len(rows):
            batch_count = min(max_rows, len(rows) - offset)
            while True:
                payload = json.dumps(
                    [
                        {column: row.get(column) for column in columns}
                        for row in rows[offset : offset + batch_count]
                    ],
                    ensure_ascii=False,
                    allow_nan=False,
                )
                payload_bytes = len(payload.encode("utf-8"))
                if payload_bytes <= max_bytes or batch_count == 1:
                    break
                # Scale directly by the measured UTF-8 size. At least one row
                # must make progress; an indivisible oversized row is retained.
                reduced = max(1, batch_count * max_bytes // payload_bytes)
                batch_count = min(batch_count - 1, reduced)
            self.connection.execute(
                f"INSERT INTO {identifier(name)} SELECT item.* "
                "FROM unnest(from_json_strict(?, ?)) AS t(item)",
                [payload, relation_json],
            )
            offset += batch_count
        self.loaded.add(name)

    def materialize(self, name):
        """Measure projection/materialization separately from SQL binding/execution."""
        if name in self.loaded:
            return
        started = time.perf_counter()
        try:
            return self._materialize(name)
        finally:
            self.stage(
                "materialize", started, relation=name, completed=name in self.loaded
            )

    def _materialize(self, name):
        """Build a typed request-local relation from the declared graph record kind."""
        if name in self.loaded:
            return
        if name == "value_states":
            self.table(
                name,
                {
                    "ref": "VARCHAR",
                    "field": "VARCHAR",
                    "data_state": "VARCHAR",
                    "reason": "VARCHAR",
                    "collection_state": "VARCHAR",
                    "source_ref": "VARCHAR",
                    "observed_at": "VARCHAR",
                    "attempted_at": "VARCHAR",
                    "value_retained": "BOOLEAN",
                },
                self.states,
            )
        elif name == "provenance":
            self.table(
                name,
                {
                    "ref": "VARCHAR",
                    "source_ref": "VARCHAR",
                    "source": "VARCHAR",
                    "observed_at": "VARCHAR",
                    "last_check": "DOUBLE",
                    "issues": "VARCHAR[]",
                },
                self.provenance,
            )
        elif name in self.live_relations:
            kind = self.live_relations[name]
            declared = self.schema.kinds[kind]["fields"]
            columns = {
                "ref": "VARCHAR",
                "data_state": "VARCHAR",
                "reason": "VARCHAR",
                **{
                    key: self.sql_type(rule["type"], (kind,))
                    for key, rule in declared.items()
                },
            }
            rows = []
            for ref, (record, value, state, reason) in self.observations.items():
                if record != kind:
                    continue
                rows.append(
                    {
                        "ref": ref,
                        "data_state": state,
                        "reason": reason,
                        **(self.convert(value, kind) if value is not None else {}),
                    }
                )
            self.table(name, columns, rows)
        elif name in self.relations:
            kind = self.relations[name]
            declared = self.static[kind]["fields"]
            columns = {
                "ref": "VARCHAR",
                "parent_ref": "VARCHAR",
                "host_ref": "VARCHAR",
                "key": "JSON",
                **{
                    key: self.sql_type(rule["type"], (kind,))
                    for key, rule in declared.items()
                },
            }
            rows = [
                {
                    **{key: value for key, value in row.items() if key != "owner"},
                    **{
                        key: value
                        for key, value in self.convert(row["owner"], kind).items()
                        if key != "ref"
                    },
                }
                for row in self.rows[kind]
            ]
            self.table(name, columns, rows)
        elif name in self.root_relations:
            rule = self.root_relations[name]
            collection = collection_type(rule["type"])
            inner = collection[1] if collection else rule["type"]
            value = getattr(self.snapshot, name)
            iterator = value.items() if isinstance(value, Mapping) else [(name, value)]
            if inner in self.static and not collection_type(inner):
                self.materialize(relation_name(inner))
                self.connection.execute(
                    f"CREATE VIEW {identifier(name)} AS SELECT * FROM {identifier(relation_name(inner))} WHERE parent_ref = 'graph' AND (starts_with(ref, 'graph/{name}/') OR ref = 'graph/{name}')"
                )
                self.loaded.add(name)
            else:
                self.table(
                    name,
                    {"key": "JSON", "value": self.sql_type(inner)},
                    [
                        {"key": plain(key), "value": self.convert(item, inner)}
                        for key, item in iterator
                    ],
                )
        else:
            raise QueryError(
                f"unknown_relation: {name}; use the declared topology2 catalogue"
            )

    def dependencies(self, statement: SqlStatement) -> set[str]:
        """Inspect DuckDB's own parsed AST, including parameterized SQL and CTEs.

        get_table_names binds SQL before returning names, which fails on missing
        relations, lateral nested lists and positional parameters. No custom SQL
        grammar or expression evaluator is used here.
        """
        statements = self.connection.extract_statements(statement.sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise QueryError("read_only_sql_required: exactly one SELECT or WITH query")
        document = json.loads(
            self.connection.execute(
                "SELECT json_serialize_sql(?)", [statement.sql]
            ).fetchone()[0]
        )
        if document.get("error"):
            raise QueryError("unsupported_sql_ast")
        tables = set()

        def visit(node, ctes=frozenset()):
            if isinstance(node, list):
                for item in node:
                    visit(item, ctes)
            elif isinstance(node, dict):
                definitions = node.get("cte_map", {}).get("map", [])
                names = {entry["key"].lower() for entry in definitions}
                for entry in definitions:
                    # A nonrecursive CTE body may refer to the base relation of
                    # its own name; its outer consumers see the CTE instead.
                    body = entry["value"]["query"]["node"]
                    recursive = body.get("type") == "RECURSIVE_CTE_NODE"
                    visible = names if recursive else names - {entry["key"].lower()}
                    visit(entry["value"], ctes | visible)
                ctes = ctes | names
                if node.get("type") == "BASE_TABLE":
                    if node.get("schema_name") not in {"", "main"} or node.get(
                        "catalog_name"
                    ):
                        raise QueryError("external_catalog_not_allowed")
                    name = node["table_name"].lower()
                    if name not in ctes:
                        tables.add(name)
                if node.get("class") == "FUNCTION" and node.get(
                    "function_name", ""
                ).lower() in {"query", "query_table", "json_execute_serialized_sql"}:
                    raise QueryError("dynamic_sql_not_allowed")
                for key, value in node.items():
                    if key != "cte_map":
                        visit(value, ctes)

        visit(document)
        return tables

    def validate(self, statement: SqlStatement):
        for table in self.dependencies(statement):
            self.materialize(table)
        # Bind and type-check the whole plan before any source reads.
        started = time.perf_counter()
        try:
            self.connection.execute("EXPLAIN " + statement.sql, statement.parameters)
        finally:
            self.stage("bind", started)

    def select(self, statement):
        """Time native execution, fetching and exact output conversion together."""
        started = time.perf_counter()
        try:
            with progress_operation("sql_execute", statements=1) as measured:
                rows = self._select(statement)
                measured["rows"] = len(rows)
        except BaseException:
            self.stage("select", started, completed=False)
            raise
        self.stage("select", started, completed=True, row_count=len(rows))
        return rows

    def _select(self, statement):
        """Run a bounded native SELECT and preserve each returned value's type."""
        self.check()
        cursor = self.connection.execute(statement.sql, statement.parameters)
        columns = [item[0] for item in cursor.description]
        if len(columns) != len(set(columns)):
            raise QueryError("duplicate_result_columns: use distinct SQL aliases")
        rows = cursor.fetchmany(self.limits.max_rows + 1)
        if len(rows) > self.limits.max_rows:
            raise QueryError(
                "row_limit: use aggregation or a narrower selection; no rows were silently truncated"
            )
        return [dict(zip(columns, output(row), strict=True)) for row in rows]

    def prepare(self, plan: SqlPlan):
        if not self.projection:
            self.index()
        if plan.live:
            # Selection may only use static relations. Live/provenance placeholders
            # are for binding final SQL, never for determining source identities.
            names = self.dependencies(plan.live)
            if names & (set(self.live_relations) | {"provenance"}):
                raise QueryError("live_selection_must_be_static")
            self.validate(plan.live)
        self.validate(plan)
        for statement in plan.summaries.values():
            self.validate(statement)
        selected = self.select(plan.live) if plan.live else []
        if any(
            set(row) != {"ref"} or row["ref"] not in self.owners for row in selected
        ):
            raise QueryError("live_selection_must_return_known_owner_ref_only")
        refs = list(dict.fromkeys(row["ref"] for row in selected))
        if len(refs) > self.limits.max_live_owners:
            raise QueryError("live_owner_limit")
        return refs

    async def collect(self, refs):
        if self.projection and self.live_enabled and refs and self.limits.live_ttl_seconds > 0:
            # Startup publishes the first Live generation. Foreground queries
            # keep reading it while JobQueue stages the next transaction.
            if self.projection.live_updated is None:
                await self.projection.ensure_live(self.limits)
            with progress_operation("live_cache", owners=len(refs),
                                    age_seconds=round(time.monotonic() - self.projection.live_updated, 2),
                                    ttl_seconds=self.limits.live_ttl_seconds,
                                    stale=time.monotonic() - self.projection.live_updated >= self.limits.live_ttl_seconds,
                                    cached=True):
                self.cached_live = True
                self.selected_refs = refs
            return
        components = (
            self.projection.components if self.projection else
            bind_components(self.snapshot, self.reader.catalogue) if refs else {}
        )
        specs = {
            binding["owner"]: binding["record"] for binding in self.schema.bindings
        }
        sources: dict[int, Any] = {}
        for ref in refs:
            owner = self.owners[ref]
            if type(owner).__name__ not in specs:
                raise QueryError(f"owner_has_no_live_binding: {ref}")
            binding = components.get(id(owner))
            if binding:
                sources.update((id(service), service) for service in binding.services)
            else:
                sources[id(owner)] = owner
        grouped = defaultdict(dict)
        bindings = {}
        for owner_id, owner in sources.items():
            try:
                name, spec = self.reader.catalogue.binding(owner)
                arguments = {
                    key: getattr(owner, attribute)
                    for key, attribute in spec["owners"][type(owner).__name__].items()
                }
                if any(
                    not isinstance(value, str) or not value
                    for value in arguments.values()
                ):
                    raise ValueError("missing monitoring identity")
                identity = tuple(sorted(arguments.items()))
                grouped[spec["query"]][identity] = arguments
                bindings[owner_id] = (name, spec, arguments)
            except (ValueError, KeyError) as exc:
                bindings[owner_id] = str(exc)
        batches = []
        for query, arguments in grouped.items():
            spec = next(spec for spec in self.reader.catalogue.live.values() if spec["query"] == query)
            template = self.reader.queries[query]
            expected = {f"{column} = {value}" for column, value in spec["identity"].items()}
            # Widen a service selection to its hosts, then match exact identities
            # locally. One host predicate replaces hundreds of host/service pairs.
            scoped = (len(arguments) > self.limits.live_batch_size and
                      set(template.filters) == expected and
                      "$name" in spec["identity"].values() and template.filter_or is None)
            if scoped:
                names = list(dict.fromkeys(item["name"] for item in arguments.values()))
                for offset in range(0, len(names), self.limits.live_batch_size):
                    selected_names = set(names[offset:offset + self.limits.live_batch_size])
                    batch = [item for item in arguments.values() if item["name"] in selected_names]
                    batches.append((query, batch, True))
            else:
                values = list(arguments.values())
                batches.extend((query, values[offset:offset + self.limits.live_batch_size], False)
                               for offset in range(0, len(values), self.limits.live_batch_size))
        if len(batches) > self.limits.max_live_batches:
            raise QueryError("live_batch_limit")
        raw = {}
        source_times = {}
        async def read_batch(query, arguments, scoped):
            self.check()
            if not self.live_enabled:
                return query, arguments, {}, "not_collected", "source_disabled: checkmk", None
            self.reads += 1
            spec = next(spec for spec in self.reader.catalogue.live.values() if spec["query"] == query)
            try:
                with progress_operation("source_read", operation=query, owners=len(arguments)) as measured:
                    rows = await (self.reader.run_scope(query, arguments) if scoped
                                  else self.reader.run_batch(query, arguments))
                    measured["rows"] = len(rows)
                observed_at = datetime.now(UTC).isoformat()
                indexed = defaultdict(list)
                requested = {tuple(sorted(item.items())) for item in arguments}
                names = {item["name"] for item in arguments} if scoped else set()
                for row in rows:
                    identity = tuple(sorted((value[1:], row.get(column))
                                            for column, value in spec["identity"].items()))
                    if (scoped and dict(identity).get("name") not in names) or (not scoped and identity not in requested):
                        raise LivestatusError("batch returned an unrequested monitoring identity")
                    indexed[identity].append(row)
                return query, arguments, indexed, None, None, observed_at
            except (LivestatusError, OSError, ValueError) as exc:
                return query, arguments, {}, "failed", f"{type(exc).__name__}: {exc}", None
        with progress_operation("collecting_evidence", node="live_read_fleet", owners=len(refs),
                                batches=len(batches)):
            outcomes = await asyncio.gather(*(read_batch(*batch) for batch in batches))
        with progress_operation("collecting_evidence", node="live_decode", owners=len(refs)):
            for query, arguments, indexed, failure, failure_reason, observed_at in outcomes:
                spec = next(spec for spec in self.reader.catalogue.live.values() if spec["query"] == query)
                for item in arguments:
                    identity = tuple(sorted(item.items()))
                    matching = indexed.get(identity, [])
                    state = failure or ("present" if len(matching) == spec["rows"] else
                                        "absent" if not matching else "failed")
                    reason = failure_reason or (None if state == "present" else
                                               "no matching monitoring object" if state == "absent" else
                                               "ambiguous monitoring identity")
                    raw[query, identity] = (matching[0] if state == "present" else None, state, reason)
                    source_times[query, identity] = observed_at
            decoded = {}
            decoded_sources = {}
            for owner_id, binding in bindings.items():
                if isinstance(binding, str):
                    decoded[owner_id] = (None, "not_collected", binding)
                    continue
                name, spec, arguments = binding
                row, state, reason = raw[spec["query"], tuple(sorted(arguments.items()))]
                try:
                    source_key = (name, tuple(sorted(arguments.items())))
                    if source_key not in decoded_sources:
                        decoded_sources[source_key] = (
                            self.reader.catalogue.decode(
                                name,
                                row,
                                observed_at=source_times[
                                    spec["query"], tuple(sorted(arguments.items()))
                                ],
                            )
                            if row is not None
                            else None
                        )
                    value = decoded_sources[source_key]
                except ValueError as exc:
                    value, state, reason = None, "failed", str(exc)
                decoded[owner_id] = value, state, reason
            for ref in refs:
                owner = self.owners[ref]
                binding = components.get(id(owner))
                if binding:
                    failures = [
                        decoded[id(service)]
                        for service in binding.services
                        if decoded[id(service)][1] != "present"
                    ]
                    if failures:
                        value, state, reason = None, failures[0][1], failures[0][2]
                    elif not binding.services:
                        value, state, reason = (
                            None,
                            "not_collected",
                            "; ".join(binding.issues) or "no declared source service",
                        )
                    else:
                        value = observe_component(
                            self.reader.catalogue,
                            binding.name,
                            tuple(
                                LiveSource(
                                    host_name=service.checkmk_host_name,
                                    description=service.checkmk_description,
                                    check_command=service.check_command or "",
                                    observation=decoded[id(service)][0],
                                )
                                for service in binding.services
                            ),
                            binding.issues,
                        )
                        state, reason = "present", None
                else:
                    value, state, reason = decoded[id(owner)]
                record = specs[type(owner).__name__]
                self.observations[ref] = record, value, state, reason
                if state != "present":
                    self.issues.append({"ref": ref, "data_state": state, "reason": reason})
                if value is not None:
                    live_sources = value.sources if binding else [None]
                    for source in live_sources:
                        observation = source.observation if source else value
                        source_ref = (
                            json.dumps(
                                [source.host_name, source.description], ensure_ascii=False
                            )
                            if source
                            else ref
                        )
                        self.provenance.append(
                            {
                                "ref": ref,
                                "source_ref": source_ref,
                                "source": "checkmk_livestatus",
                                "observed_at": observation.observed_at,
                                "last_check": observation.last_check,
                                "issues": list(getattr(value, "issues", ())),
                            }
                        )
                    for name in self.schema.kinds[record]["fields"]:
                        field_value = getattr(value, name)
                        field_state = (
                            "present" if field_value is not None else "not_collected"
                        )
                        self.states.append(
                            {
                                "ref": ref,
                                "field": "live." + name,
                                "data_state": field_state,
                                "reason": "observation has no value"
                                if field_value is None
                                else None,
                            }
                        )
                        # Field-level absence belongs to value_states and to the
                        # query's explicit known/unknown aggregates. Treating every
                        # nullable field as a global query issue produced hundreds
                        # of irrelevant records even when the field was not selected.
            self.find_decimals([item[1] for item in self.observations.values()])
            self.find_decimals(
                [getattr(item[1], "metrics", None) for item in self.observations.values()]
            )

    def find_decimals(self, value):
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise QueryError("non_finite_decimal")
            scale = max(0, -value.as_tuple().exponent)
            integer = max(0, len(value.as_tuple().digits) + value.as_tuple().exponent)
            self.decimal_scale = max(self.decimal_scale, scale)
            self.decimal_integer_digits = max(self.decimal_integer_digits, integer)
        elif isinstance(value, MetricSet):
            self.find_decimals(value.observations)
        elif is_dataclass(value):
            for field in fields(value):
                self.find_decimals(getattr(value, field.name))
        elif isinstance(value, Mapping):
            self.find_decimals(list(value.values()))
        elif isinstance(value, (list, tuple)):
            for item in value:
                self.find_decimals(item)
        if self.decimal_scale + self.decimal_integer_digits > 38:
            raise QueryError(
                "decimal_precision_limit: value cannot be represented exactly by DuckDB DECIMAL(38)"
            )

    def finish(self, plan):
        if self.cached_live:
            return self.finish_cached(plan)
        # Rebuild binding placeholders using the one set of collected observations.
        for name in list(
            self.loaded & (set(self.live_relations) | {"provenance", "value_states"})
        ):
            if self.projection and name == "value_states":
                if self.states:
                    self.loaded.remove(name)
                continue
            self.connection.execute(f"DROP TABLE {identifier(name)}")
            self.loaded.remove(name)
        self.validate(plan)
        for statement in plan.summaries.values():
            self.validate(statement)
        if self.projection and self.states and "value_states" in self.loaded:
            self.connection.execute("CREATE TEMP TABLE _observed_states AS SELECT * FROM value_states")
            self.connection.execute("DROP TABLE value_states")
            self.connection.execute("CREATE TEMP VIEW value_states AS SELECT * FROM memory.main.value_states UNION ALL SELECT * FROM _observed_states")
        rows = self.select(plan)
        summaries = {
            name: self.select(statement) for name, statement in plan.summaries.items()
        }
        counts = Counter(item[2] for item in self.observations.values())
        return {
            "rows": rows,
            "summaries": summaries,
            "query_complete": not self.issues,
            "issues": self.issues,
            "coverage": {
                "graph_objects": len(self.owners),
                "live_owners": len(self.observations),
                "live_source_reads": self.reads,
                "data_states": dict(counts),
            },
            "live_provenance": self.provenance,
        }

    def finish_cached(self, plan):
        """Read one MVCC snapshot of native Live tables, restricted to this scope."""
        self.connection.execute("BEGIN TRANSACTION")
        try:
            for name in list(self.loaded & (set(self.live_relations) | {"provenance"})):
                self.connection.execute(f"DROP TABLE {identifier(name)}")
                self.loaded.remove(name)
            self.connection.execute("CREATE TEMP TABLE _requested_live AS SELECT unnest(?) AS ref", [self.selected_refs])
            for name in [*self.live_relations, "provenance"]:
                self.connection.execute(f"CREATE TEMP VIEW {identifier(name)} AS SELECT l.* FROM _live.{identifier(name)} l JOIN _requested_live r USING(ref)")
                self.loaded.add(name)
            self.connection.execute("CREATE TEMP VIEW value_states AS SELECT * FROM memory.main.value_states UNION ALL SELECT l.* FROM _live.value_states l JOIN _requested_live r USING(ref)")
            rows = self.select(plan)
            summaries = {name: self.select(statement) for name, statement in plan.summaries.items()}
            states = self.connection.execute("SELECT l.data_state,count(*) FROM _live.owner_states l JOIN _requested_live r USING(ref) GROUP BY l.data_state").fetchall()
            issues = [json.loads(row[0]) for row in self.connection.execute("SELECT l.issue FROM _live.issues l JOIN _requested_live r USING(ref)").fetchall()]
            provenance = self.select(SqlStatement(sql="SELECT * FROM provenance"))
            stamp, ttl, reads = self.connection.execute("SELECT observed_at,ttl_seconds,source_reads FROM _live.metadata").fetchone()
            self.connection.execute("COMMIT")
            age = max(0, (datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds())
            return {"rows": rows, "summaries": summaries, "query_complete": not issues,
                    "issues": issues, "coverage": {"graph_objects": len(self.owners),
                    "live_owners": len(self.selected_refs), "live_source_reads": self.reads,
                    "data_states": dict(states)}, "live_provenance": provenance,
                    "live_cache": {"observed_at": stamp, "age_seconds": round(age, 3),
                                   "ttl_seconds": ttl, "stale": age >= ttl,
                                   "source_reads_at_refresh": reads,
                                   "last_refresh_error": self.projection.live_last_error,
                                   "last_refresh_attempted_at": self.projection.live_attempted_at}}
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise


async def execute_sql(snapshot, reader, limits, request, *, live_enabled, projection=None):
    try:
        plan = SqlPlan.model_validate(request)
    except ValueError as exc:
        raise QueryError(f"invalid_sql_plan: {exc}") from exc
    execution = SqlExecution(snapshot, reader, limits, live_enabled=live_enabled, projection=projection)
    started = time.perf_counter()
    try:
        phase_started = time.perf_counter()
        with progress_operation("sql_prepare", statements=1 + len(plan.summaries) + bool(plan.live)) as measured:
            refs = await run_worker(execution, execution.prepare, plan)
            measured["owners"] = len(refs)
        execution.stage("prepare", phase_started, live_owners=len(refs))
        remaining = max(
            0, limits.timeout_seconds - (time.monotonic() - execution.started)
        )
        try:
            phase_started = time.perf_counter()
            await asyncio.wait_for(execution.collect(refs), timeout=remaining)
            execution.stage("collect", phase_started, live_source_reads=execution.reads)
        except asyncio.TimeoutError as exc:
            raise QueryError("query_timeout_or_cancelled") from exc
        phase_started = time.perf_counter()
        with progress_operation("sql_result") as measured:
            result = await run_worker(execution, execution.finish, plan)
            measured["rows"] = len(result["rows"])
        execution.stage("finish", phase_started, row_count=len(result["rows"]))
        return result
    except duckdb.Error as exc:
        raise QueryError(f"sql_error: {exc}") from exc
    finally:
        execution.close()
        execution.stage("execution", started)


async def run_worker(execution, function, *arguments):
    task = asyncio.create_task(asyncio.to_thread(function, *arguments))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        execution.interrupt()
        try:
            await task
        except (duckdb.Error, QueryError):
            pass
        raise


class SqlGeneration:
    """Own native static and TTL Live tables for one published graph generation.

    Each query duplicates the connection handle, sharing native storage but not
    TEMP tables or transactions. A pinned caller keeps this owner alive during
    refresh; an unreferenced old generation closes its owner connection.
    """

    def __init__(self, snapshot, reader, limits, *, refresh_coordinator=None):
        self.snapshot, self.reader, self.limits = snapshot, reader, limits
        self.refresh_coordinator = refresh_coordinator
        self.live_lock = asyncio.Lock()
        self.live_updated = None
        self.live_observed_at = None
        self.live_attempted_at = None
        self.live_last_error = None
        self.live_last_duration_seconds = None
        self.live_reads = 0
        self.connection = None
        builder = SqlExecution(snapshot, reader, limits, live_enabled=False)
        started = time.perf_counter()
        try:
            builder.index()
            for name in sorted(set(builder.relations) | set(builder.root_relations) | {"value_states"}):
                builder.materialize(name)
            builder.connection.execute("CREATE SCHEMA _live")
            self.connection = builder.connection
            self.owners, self.refs = builder.owners, builder.refs
            self.loaded = frozenset(builder.loaded)
            self.components = bind_components(snapshot, reader.catalogue)
            self.live_refs = [ref for ref, owner in self.owners.items()
                              if type(owner).__name__ in {binding["owner"] for binding in builder.schema.bindings}]
            memory = builder.connection.execute("SELECT sum(memory_usage_bytes) FROM duckdb_memory()").fetchone()[0]
            builder.stage("generation_ready", started, graph_objects=len(self.owners),
                          static_relations=len(self.loaded), native_memory_bytes=memory)
        except BaseException:
            builder.close()
            self.connection = None
            raise
        else:
            builder.timer.cancel()
            builder.timer.join()
            builder.timer = None

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def __del__(self):
        self.close()

    async def ensure_live(self, limits=None, *, force=False):
        """Coordinate lazy Live publication with static generation replacement."""
        if self.refresh_coordinator is None:
            return await self._ensure_live(limits, force=force)
        async with self.refresh_coordinator:
            return await self._ensure_live(limits, force=force)

    async def _ensure_live(self, limits=None, *, force=False):
        """Publish Live while the repository-wide refresh coordinator is held."""
        limits = limits or self.limits
        async with self.live_lock:
            if (not force and self.live_updated is not None and
                    time.monotonic() - self.live_updated < limits.live_ttl_seconds):
                return 0
            if len(self.live_refs) > limits.max_live_owners:
                raise QueryError("live_owner_limit: proactive fleet exceeds configured bound")
            with progress_operation("live_refresh", owners=len(self.live_refs),
                                    ttl_seconds=limits.live_ttl_seconds) as measured:
                refresh_timeout = limits.live_refresh_timeout_seconds
                writer = SqlExecution(
                    self.snapshot,
                    self.reader,
                    limits.model_copy(
                        update={
                            "live_ttl_seconds": 0,
                            "timeout_seconds": refresh_timeout,
                        }
                    ),
                    live_enabled=True,
                    projection=self,
                )
                observed_at = datetime.now(UTC).isoformat()
                self.live_attempted_at = observed_at
                try:
                    await asyncio.wait_for(
                        writer.collect(self.live_refs), timeout=refresh_timeout
                    )
                    failed = [issue for issue in writer.issues if issue.get("data_state") == "failed"]
                    if failed:
                        measured["error"] = "live_source_failure"
                    if failed and self.live_updated is not None:
                        self.live_last_error = f"{len(failed)} Live owners failed during refresh"
                        measured["reason"] = "previous_live_retained"
                        measured["error"] = "live_source_failure"
                        writer.stage("live_refresh", writer.started, live_owners=len(self.live_refs),
                                     source_reads=writer.reads, retained_previous=True,
                                     failed_owners=len(failed))
                        return writer.reads
                    with progress_operation("live_publish", owners=len(self.live_refs)):
                        await run_worker(writer, self._publish_live, writer, observed_at, limits.live_ttl_seconds)
                    self.live_updated = time.monotonic()
                    self.live_observed_at = observed_at
                    self.live_last_error = (
                        f"{len(failed)} Live owners failed during initial refresh" if failed else None
                    )
                    self.live_reads = writer.reads
                    writer.stage("live_refresh", writer.started, live_owners=len(self.live_refs),
                                 source_reads=writer.reads, ttl_seconds=limits.live_ttl_seconds)
                    return writer.reads
                except BaseException as exc:
                    self.live_last_error = f"{type(exc).__name__}: Live refresh failed"
                    raise
                finally:
                    self.live_last_duration_seconds = time.monotonic() - writer.started
                    writer.close()

    def _publish_live(self, writer, stamp, ttl):
        # Typed values/parsed decimals are built once per TTL, never per question.
        for name in writer.live_relations:
            writer.materialize(name)
        writer.materialize("provenance")
        writer.loaded.discard("value_states")
        writer.materialize("value_states")
        writer.table("_owner_states", {"ref": "VARCHAR", "data_state": "VARCHAR"},
                     [{"ref": ref, "data_state": item[2]} for ref, item in writer.observations.items()])
        writer.table("_issues", {"ref": "VARCHAR", "issue": "JSON"},
                     [{"ref": item["ref"], "issue": json.dumps(item, ensure_ascii=False)} for item in writer.issues])
        writer.table("_metadata", {"observed_at": "VARCHAR", "ttl_seconds": "DOUBLE", "source_reads": "BIGINT"},
                     [{"observed_at": stamp, "ttl_seconds": ttl, "source_reads": writer.reads}])
        writer.connection.execute("BEGIN TRANSACTION")
        try:
            for source, target in [(name, name) for name in [*writer.live_relations, "provenance", "value_states"]] + [
                    ("_owner_states", "owner_states"), ("_issues", "issues"), ("_metadata", "metadata")]:
                writer.connection.execute(f"CREATE OR REPLACE TABLE _live.{identifier(target)} AS SELECT * FROM temp.main.{identifier(source)}")
            writer.connection.execute("COMMIT")
        except BaseException:
            writer.connection.execute("ROLLBACK")
            raise
