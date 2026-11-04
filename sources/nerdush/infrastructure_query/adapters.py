"""Declared resident and Livestatus capabilities for the common query engine.

Adapters fetch source records. They never apply the final mixed-source filters,
arithmetic or aggregation; those belong to the single compiled query plan.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
from copy import deepcopy

from nerdush.topology2.query_common import OwnerContext, QueryError


def nested_row(row: dict) -> dict:
    """Reconstruct projected declared paths without flattening collection values."""
    result = {}
    for path, value in row.items():
        target = result
        parts = path.split(".")
        for segment in parts[:-1]:
            existing = target.get(segment)
            if existing is None:
                existing = {}
                target[segment] = existing
            if not isinstance(existing, dict):
                raise QueryError(f"projection_path_conflict: {path}")
            target = existing
        leaf = parts[-1]
        if isinstance(target.get(leaf), dict) and isinstance(value, dict):
            target[leaf].update(deepcopy(value))
        else:
            target[leaf] = deepcopy(value)
    return result


_RECORD_TYPES: dict[str, type] = {}


def named_record(kind: str, value: dict | None) -> dict | None:
    """Keep declared ancestor names available to native LQL owner aliases."""
    if value is None:
        return None
    record_type = _RECORD_TYPES.get(kind)
    if record_type is None:
        record_type = type(kind, (dict,), {})
        _RECORD_TYPES[kind] = record_type
    return record_type(value)


def row_context(row: dict, kind: str, schema) -> OwnerContext:
    """Restore owner links needed by host, parent, ancestor aliases and key."""
    ancestors = list(schema.ancestors)
    host_value = row if kind in {"Host", "MonitoringTarget"} else row.get("host")
    host_kind = next((value for value in reversed((*schema.ancestors, kind))
                      if value in {"Host", "MonitoringTarget"}), "Host")
    host = named_record(host_kind, host_value) if isinstance(host_value, dict) else None
    parent_values = {}
    current = row.get("parent")
    for ancestor in reversed(ancestors):
        if isinstance(current, dict):
            parent_values[ancestor] = current
            current = current.get("parent")
    owner = None
    for ancestor in ancestors:
        value = deepcopy(parent_values.get(ancestor) or {})

        def merge_fields(left, right):
            """Combine correlated owner projections without losing sibling paths."""
            for name, item in right.items():
                if isinstance(item, dict) and isinstance(left.get(name), dict):
                    merge_fields(left[name], item)
                else:
                    left[name] = item

        alias_value = row.get(ancestor.lower())
        if isinstance(alias_value, dict):
            merge_fields(value, alias_value)
        if ancestor in {"Host", "MonitoringTarget"} and host is not None:
            # The same owner can be projected through host.* and parent.*;
            # retain both sets of requested leaves in its parent record.
            combined = dict(value) if isinstance(value, dict) else {}

            merge_fields(combined, host)
            host = named_record(ancestor, combined)
            value = host
        record = named_record(ancestor, value if isinstance(value, dict) else {})
        owner = OwnerContext(host, record.get("key"), owner, record)
    return OwnerContext(host, row.get("key"), owner, row)


class GraphAdapter:
    """Read typed static paths through the existing resident result lifecycle."""

    name = "cache"
    requires_target = False

    def __init__(self, graph):
        """Use an explicit application graph service and no mutable request scope."""
        self.graph = graph

    def supports(self, path: str) -> bool:
        """Check declared collection traversal rather than guessing from row data."""
        try:
            self.graph.schema.traversal(path.split("."))
            return True
        except (QueryError, AttributeError):
            return False

    async def describe(self, path: str) -> dict:
        """Publish local paths and declared owner paths without reading a snapshot."""
        kind, schema = self.graph.schema.traversal(path.split("."))
        fields = {}

        def visit(current, prefix="", seen=()):
            """Include branches and scalar leaves; collections remain whole branches."""
            if current in seen:
                return
            for name, spec in schema.kinds.get(current, {}).get("fields", {}).items():
                key = prefix + name
                fields[key] = deepcopy(spec)
                declared = spec["type"].removesuffix("?")
                if declared in schema.kinds:
                    visit(declared, key + ".", (*seen, current))

        visit(kind)
        if "key" not in fields:
            fields["key"] = {"type": schema.key_type}
        if "Host" in schema.kinds:
            host_kind = next((value for value in reversed((*schema.ancestors, kind))
                              if value in {"Host", "MonitoringTarget"}), "Host")
            visit(host_kind, "host.")
        for depth, ancestor in enumerate(reversed(schema.ancestors), 1):
            visit(ancestor, "parent." * depth)
            if ancestor != "Snapshot":
                visit(ancestor, ancestor.lower() + ".")
        return fields

    async def read(self, path: str, fields: tuple[str, ...], *, filters=(), identities=None,
                   time_range=None, freshness=None, scope: str) -> dict:
        """Materialize complete source rows and restore requested nested paths."""
        if time_range:
            raise QueryError("resident_source_has_no_historical_time_window")
        kind, schema = self.graph.schema.traversal(path.split("."))
        requested = list(dict.fromkeys(fields))
        if not requested:
            requested = list(schema.kinds[kind]["fields"])
        for identity_path in ("key", "host.name", "host.asset"):
            try:
                schema.path_type(kind, identity_path.split("."))
            except QueryError:
                continue
            if identity_path not in requested:
                requested.append(identity_path)
        labels = {f"source_field_{index}": field for index, field in enumerate(requested)}
        lines = [f"GET {path}", "Columns: " + ", ".join(
            f"{field} AS {label}" for label, field in labels.items())]
        lines.extend(f"{name}: {value}" for name, value in filters)
        if identities is not None:
            names = list(dict.fromkeys(str(item.get("name") or item.get("canonical_name"))
                                       for item in identities if item.get("name") or item.get("canonical_name")))
            if not names:
                return {"rows": [], "source": "topology", "query_complete": True,
                        "_contexts": [], "columns": requested, "issues": []}
            identity_field = "name" if kind in {"Host", "MonitoringTarget"} else "host.name"
            lines.extend(f"Filter: {identity_field} = {json.dumps(name)}" for name in names)
            if len(names) > 1:
                lines.append(f"Or: {len(names)}")
        preview = await self.graph.query({"query": "\n".join(lines)}, scope=scope,
                                         static_enabled=True, live_enabled=False)
        if preview.get("error"):
            return preview
        full = deepcopy(self.graph.result(preview["result_ref"], scope=scope)) if preview.get("result_ref") else deepcopy(preview)
        rows = []
        for row in full.get("rows", []):
            flat = {path_name: row.get(label) for label, path_name in labels.items()}
            rows.append(nested_row(flat))
        full["rows"] = rows
        full["columns"] = list(labels.values())
        full["column_paths"] = {field: field for field in labels.values()}
        full["column_units"] = {labels.get(label, label): value
                                for label, value in full.get("column_units", {}).items()}
        observations = full.get("observations", {})
        observations["columns"] = {labels.get(label, label): value
                                   for label, value in observations.get("columns", {}).items()}
        for override in observations.get("row_overrides", {}).values():
            override["cells"] = {labels.get(label, label): value
                                 for label, value in override.get("cells", {}).items()}
        full["_contexts"] = [row_context(row, kind, schema) for row in rows]
        return full


class LiveAdapter:
    """Discover native table columns and fetch narrow raw socket selections."""

    name = "checkmk"
    requires_target = False

    def __init__(self, live, protocol: dict, *, timezone='UTC'):
        """Load allowed logical tables and observation roles from YAML declarations."""
        self.live = live
        self.capability = protocol["source_capabilities"][self.name]
        self.timezone = timezone
        self._descriptions = {}
        self._lock = asyncio.Lock()

    def supports(self, path: str) -> bool:
        """Leave actual table existence to dynamic Livestatus column discovery."""
        return self.live is not None and path not in self.capability["excluded_collections"] and bool(
            re.fullmatch(self.capability["collection_pattern"], path))

    async def describe(self, path: str) -> dict:
        """Read typed declarations once per table without maintaining a field list."""
        if path in self._descriptions:
            return deepcopy(self._descriptions[path])
        async with self._lock:
            if path not in self._descriptions:
                response = await self.live.query(
                    f"GET columns\nColumns: name type description\nFilter: table = {path}")
                if response.get("error"):
                    raise QueryError(str(response["error"]))
                fields = {}
                for row in response.get("rows", []):
                    name = row.get("name")
                    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                        continue
                    declared = self.capability["column_types"].get(row.get("type"), "unknown")
                    fields[name] = {"type": declared, "description": row.get("description", "")}
                self._descriptions[path] = fields
        return deepcopy(self._descriptions[path])

    async def read(self, path: str, fields: tuple[str, ...], *, filters=(), identities=None,
                   time_range=None, freshness=None, scope=None, options=None) -> dict:
        """Fetch declared native columns without final limits, sorting or aggregation."""
        if options:
            raise QueryError('unsupported_live_source_options')
        descriptor = await self.describe(path)
        requested = list(dict.fromkeys(fields or descriptor.keys()))
        if any(field not in descriptor or "." in field for field in requested):
            raise QueryError("native_projection_requires_declared_columns")
        observed = self.capability["observation_fields"].get(path)
        if observed and observed in descriptor and observed not in requested:
            requested.append(observed)
        for field in self.capability.get('refresh_fields', {}).get(path, []):
            if field in descriptor and field not in requested:
                requested.append(field)
        for identity_field in self.capability.get("identity", {}).get(path, {}).values():
            if identity_field in descriptor and identity_field not in requested:
                requested.append(identity_field)
        lines = [f"GET {path}", "Columns: " + " ".join(requested)]
        lines.extend(f"{name}: {value}" for name, value in filters)
        window = None
        if time_range:
            from .windows import time_window
            binding = self.capability.get('time_windows', {}).get(path)
            if not binding or binding['field'] not in descriptor or binding.get('unit') != 'unix_second':
                raise QueryError('live_source_has_no_declared_time_window_binding')
            _, start, end = time_window(time_range, self.timezone)
            window = {'start': start.isoformat(), 'end': end.isoformat(), 'timezone': self.timezone,
                      'field': binding['field'], 'unit': binding['unit']}
            # Native event time is an integer Unix second, unlike check times
            # of arbitrary monitoring columns. No final row limit is applied.
            lines.extend([f"Filter: {binding['field']} >= {math.ceil(start.timestamp())}",
                          f"Filter: {binding['field']} <= {math.floor(end.timestamp())}"])
        if identities is not None:
            identity_field = self.capability.get("identity", {}).get(path, {}).get("name")
            names = list(dict.fromkeys(str((item.get('locators') or {}).get('checkmk_host')
                                           or item.get("name") or item.get("canonical_name"))
                                       for item in identities if (item.get('locators') or {}).get('checkmk_host')
                                       or item.get("name") or item.get("canonical_name")))
            if not identity_field:
                raise QueryError("source_has_no_target_identity_binding")
            if not names:
                return {"rows": [], "source": "livestatus", "query_complete": True,
                        "columns": requested, "issues": []}
            # Escape all identity values as regex atoms. No identity value can
            # inject an LQL header or change the stack-operation structure.
            if any("\r" in name or "\n" in name for name in names):
                raise QueryError("identity_contains_line_break")
            pattern = "^(?:" + "|".join(re.escape(name) for name in names) + ")$"
            lines.append(f"Filter: {identity_field} ~ {pattern}")
        result = await self.live.query("\n".join(lines))
        result.setdefault("column_paths", {name: name for name in requested})
        if window is not None:
            result['time_window'] = window
        return result

    async def execute_native(self, request) -> dict:
        """Execute a validated native subset without downloading aggregate inputs."""
        return await self.live.query(request.query)
