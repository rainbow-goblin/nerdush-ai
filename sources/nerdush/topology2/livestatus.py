"""Read-only Livestatus access owned by this package.

Named query templates instead of raw LQL, ``$name`` arguments substituted by
the reader, allowed tables and column identifiers checked when the catalogue loads,
and a cache that lasts one collection pass so the services of a host are
fetched once however many branches ask for them.

Nothing outside this module builds an LQL line.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ALLOWED_TABLES = {
    "hosts", "services", "hostgroups", "servicegroups", "contactgroups",
    "columns", "eventconsoleevents", "eventconsolehistory",
}
_FORBIDDEN_IN_VALUE = re.compile(r"[\r\n]")


class LivestatusError(RuntimeError):
    """The socket refused, timed out or answered something unusable."""


@dataclass(frozen=True, slots=True)
class Query:
    """One named request template."""

    table: str
    columns: tuple[str, ...]
    filters: tuple[str, ...] = ()
    filter_or: int | None = None
    order_by: tuple[str, ...] = ()
    limit: int | None = None


@dataclass(slots=True)
class LivestatusReader:
    """Executes named queries and remembers answers for the length of one pass."""

    socket_path: str
    socat_binary: str = "socat"
    timeout_seconds: float = 30.0
    max_concurrent: int = 4
    queries: dict[str, Query] = field(default_factory=dict)
    _cache: dict[tuple[str, tuple[tuple[str, str], ...]], list[dict[str, Any]]] = field(
        default_factory=dict, init=False, repr=False
    )
    _semaphore: asyncio.Semaphore | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        for name, query in self.queries.items():
            self._validate(name, query)

    # Produce an early failure for a template the socket would reject.
    def _validate(self, name: str, query: Query) -> None:
        if query.table not in _ALLOWED_TABLES:
            raise ValueError(f"{name}: table {query.table!r} is not allowed")
        if not query.columns:
            raise ValueError(f"{name}: at least one column is required")
        for column in query.columns:
            if not _IDENTIFIER.match(column):
                raise ValueError(f"{name}: invalid column {column!r}")
        if query.filter_or is not None and not 2 <= query.filter_or <= len(query.filters):
            raise ValueError(f"{name}: filter_or does not match the filter count")

    def forget(self) -> None:
        """Drop the pass cache so the next pass sees current data."""
        self._cache.clear()

    async def run(self, name: str, **arguments: str) -> list[dict[str, Any]]:
        """Execute a named query and return its rows as dictionaries."""

        query = self.queries.get(name)
        if query is None:
            raise KeyError(f"unknown Livestatus query {name!r}")
        for value in arguments.values():
            if _FORBIDDEN_IN_VALUE.search(str(value)):
                raise ValueError("a Livestatus argument cannot contain a line break")
        key = (name, tuple(sorted((str(k), str(v)) for k, v in arguments.items())))
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        lines = [
            f"GET {query.table}",
            f"Columns: {' '.join(query.columns)}",
            *(f"Filter: {self._substitute(item, arguments)}" for item in query.filters),
            *((f"Or: {query.filter_or}",) if query.filter_or is not None else ()),
            *(f"OrderBy: {item}" for item in query.order_by),
            *((f"Limit: {query.limit}",) if query.limit is not None else ()),
            f"Timelimit: {max(1, math.ceil(self.timeout_seconds))}",
            "OutputFormat: json",
            "ResponseHeader: fixed16",
            "",
            "",
        ]
        rows = await self._request(lines)
        if not isinstance(rows, list):
            raise LivestatusError("Livestatus answered something that is not a list of rows")
        try:
            decoded = [dict(zip(query.columns, row, strict=True)) for row in rows]
        except (TypeError, ValueError) as exc:
            raise LivestatusError("Livestatus returned an unexpected column count") from exc
        self._cache[key] = decoded
        return decoded

    @staticmethod
    def _substitute(template: str, arguments: dict[str, str]) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in arguments:
                raise KeyError(f"missing Livestatus argument ${name}")
            return str(arguments[name])

        return re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*)", replace, template)

    async def _request(self, lines: list[str]) -> Any:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.max_concurrent)
        payload = "\n".join(lines).encode()
        async with self._semaphore:
            process = await asyncio.create_subprocess_exec(
                self.socat_binary, "-", f"UNIX-CONNECT:{self.socket_path}",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(payload), timeout=self.timeout_seconds
                )
            except asyncio.TimeoutError as exc:
                process.kill()
                await process.wait()
                raise LivestatusError("Livestatus did not answer in time") from exc
        if process.returncode:
            detail = stderr.decode(errors="replace").strip()
            raise LivestatusError(f"socat exited with {process.returncode}: {detail}")
        # fixed16 is an ASCII status/byte-count header, not part of the JSON.
        # Slice bytes before decoding: non-ASCII host and service names must
        # not change the advertised payload length.
        if len(stdout) < 16:
            raise LivestatusError("Livestatus returned an incomplete response header")
        try:
            status_text, length_text = stdout[:16].decode("ascii").strip().split()
            status, length = int(status_text), int(length_text)
        except (ValueError, UnicodeDecodeError) as exc:
            raise LivestatusError("Livestatus returned a malformed response header") from exc
        if length < 0:
            raise LivestatusError("Livestatus returned a negative response length")
        body = stdout[16:]
        if len(body) != length:
            raise LivestatusError(
                f"Livestatus returned an unexpected body length: expected {length}, got {len(body)}"
            )
        if status != 200:
            raise LivestatusError(
                f"Livestatus returned status {status}: {body.decode(errors='replace')}"
            )
        try:
            return json.loads(body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise LivestatusError("Livestatus did not answer with JSON") from exc


# Produce the reader described by the query catalogue.
def build_reader(socket_path: str, catalogue: dict[str, Any], **options: Any) -> LivestatusReader:
    queries = {
        name: Query(
            table=str(spec["table"]),
            columns=tuple(spec["columns"]),
            filters=tuple(spec.get("filters") or ()),
            filter_or=spec.get("filter_or"),
            order_by=tuple(spec.get("order_by") or ()),
            limit=spec.get("limit"),
        )
        for name, spec in (catalogue or {}).items()
    }
    return LivestatusReader(socket_path=socket_path, queries=queries, **options)
