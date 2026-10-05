"""Read-only Livestatus access owned by this package.

Named query templates instead of raw LQL, ``$name`` arguments substituted by
the reader, allowed tables and column identifiers checked when the catalogue loads,
and a cache that lasts one collection pass so the services of a host are
fetched once however many branches ask for them.

The direct model tool also uses this transport, through request_lql; its single
read-only request boundary lives in nerdush.lql.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from time import perf_counter
from typing import Any
from uuid import uuid4

from .catalogue import Catalogue, Query, compile_catalogue, default_catalogue
from .schema import Declaration

logger = logging.getLogger(__name__)
# Socat's guards are independent of the configured total request deadline.
_SOCAT_CLOSE_TIMEOUT_SECONDS = 10
_SOCAT_INACTIVITY_TIMEOUT_SECONDS = 60
_REQUEST_CONTEXT: ContextVar[tuple[str, str]] = ContextVar(
    "topology2_livestatus_request", default=("direct", "direct")
)


def _stderr_reason(stderr: bytes) -> str:
    """Report known OS error categories without echoing paths or arbitrary text."""

    text = stderr.decode(errors="replace").lower()
    for reason in (
        "connection refused", "no such file or directory", "permission denied",
        "connection reset by peer", "broken pipe", "timed out",
    ):
        if reason in text:
            return reason.replace(" ", "_")
    return "unclassified" if stderr else "empty"

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ALLOWED_TABLES = {
    "hosts", "services", "hostgroups", "servicegroups", "contactgroups",
    "columns", "eventconsoleevents", "eventconsolehistory",
}
_FORBIDDEN_IN_VALUE = re.compile(r"[\r\n]")


class LivestatusError(RuntimeError):
    """The socket refused, timed out or answered something unusable."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


async def _bounded_communicate(process, payload: bytes, limit: int, error_limit: int):
    """Drain both pipes while bounding memory and detecting oversized frames early."""
    async def send():
        process.stdin.write(payload)
        await process.stdin.drain()
        process.stdin.close()

    async def read_output():
        result = bytearray()
        while chunk := await process.stdout.read(65536):
            result.extend(chunk)
            if len(result) > limit + 16:
                raise LivestatusError("response_bytes_limit: narrow the selection or use Stats")
            if len(result) >= 16:
                try:
                    declared = int(bytes(result[:16]).decode("ascii").strip().split()[1])
                except (ValueError, IndexError, UnicodeDecodeError):
                    declared = 0  # The common framing parser reports malformed headers.
                if declared > limit:
                    raise LivestatusError("response_bytes_limit: narrow the selection or use Stats")
        return bytes(result)

    async def read_errors():
        result = bytearray()
        while chunk := await process.stderr.read(65536):
            result.extend(chunk[:max(0, error_limit - len(result))])
        return bytes(result)

    tasks = [asyncio.create_task(call()) for call in (send, read_output, read_errors, process.wait)]
    try:
        _, stdout, stderr, _ = await asyncio.gather(*tasks)
        return stdout, stderr
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@dataclass(slots=True)
class LivestatusReader:
    """Cache collection reads for one pass; always execute declared live queries."""

    socket_path: str
    socat_binary: str = "socat"
    timeout_seconds: float = 30.0
    max_concurrent: int = 4
    socat_close_timeout_seconds: float = _SOCAT_CLOSE_TIMEOUT_SECONDS
    socat_inactivity_timeout_seconds: float = _SOCAT_INACTIVITY_TIMEOUT_SECONDS
    queries: dict[str, Query] = field(default_factory=dict)
    catalogue: Catalogue = field(default_factory=default_catalogue)
    _cache: dict[tuple[str, tuple[tuple[str, str], ...]], list[dict[str, Any]]] = field(
        default_factory=dict, init=False, repr=False
    )
    _semaphore: asyncio.Semaphore | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.queries:
            self.queries = dict(self.catalogue.queries)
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
        logger.debug("TOPOLOGY2 query cache cleared entries=%s", len(self._cache))
        self._cache.clear()

    async def run(self, query_name: str, *, fresh: bool = False,
                  _read_id: str | None = None, **arguments: str) -> list[dict[str, Any]]:
        """Execute a named query and return its rows as dictionaries."""

        name = query_name
        query = self.queries.get(name)
        if query is None:
            raise KeyError(f"unknown Livestatus query {name!r}")
        fresh = fresh or any(spec["query"] == name for spec in self.catalogue.live.values())
        for value in arguments.values():
            if _FORBIDDEN_IN_VALUE.search(str(value)):
                raise ValueError("a Livestatus argument cannot contain a line break")
        key = (name, tuple(sorted((str(k), str(v)) for k, v in arguments.items())))
        cached = None if fresh else self._cache.get(key)
        if cached is not None:
            logger.debug("TOPOLOGY2 query cache hit query=%s rows=%s", name, len(cached))
            return cached
        lines = [
            f"GET {query.table}",
            f"Columns: {' '.join(query.columns)}",
            *(f"Filter: {self._substitute(item, arguments)}" for item in query.filters),
            *((f"Or: {query.filter_or}",) if query.filter_or is not None else ()),
            *(f"OrderBy: {item}" for item in query.order_by),
            *((f"Limit: {query.limit}",) if query.limit is not None else ()),
            *(f"{header}: {value.replace('$timeout_seconds', str(max(1, math.ceil(self.timeout_seconds))))}"
              for header, value in self.catalogue.headers.items()),
            "",
            "",
        ]
        request_id = _read_id or uuid4().hex[:12]
        started = perf_counter()
        token = _REQUEST_CONTEXT.set((name, request_id))
        logger.info(
            "TOPOLOGY2 query started query=%s request_id=%s table=%s columns=%s "
            "filters=%s timeout_s=%s",
            name, request_id, query.table, len(query.columns), len(query.filters), self.timeout_seconds,
        )
        try:
            rows = await self._request(lines)
            if not isinstance(rows, list):
                logger.error("TOPOLOGY2 query rejected query=%s request_id=%s stage=row_shape",
                             name, request_id)
                raise LivestatusError("Livestatus answered something that is not a list of rows")
            try:
                decoded = [dict(zip(query.columns, row, strict=True)) for row in rows]
            except (TypeError, ValueError) as exc:
                logger.error("TOPOLOGY2 query rejected query=%s request_id=%s stage=column_count "
                             "expected_columns=%s rows=%s", name, request_id, len(query.columns), len(rows))
                raise LivestatusError("Livestatus returned an unexpected column count") from exc
        except asyncio.CancelledError:
            logger.info("TOPOLOGY2 query cancelled query=%s request_id=%s elapsed_s=%.3f",
                        name, request_id, perf_counter() - started)
            raise
        except Exception as exc:
            logger.error("TOPOLOGY2 query failed query=%s request_id=%s elapsed_s=%.3f error_type=%s",
                         name, request_id, perf_counter() - started, type(exc).__name__)
            raise
        finally:
            _REQUEST_CONTEXT.reset(token)
        logger.info("TOPOLOGY2 query completed query=%s request_id=%s elapsed_s=%.3f rows=%s",
                    name, request_id, perf_counter() - started, len(decoded))
        if not fresh:
            self._cache[key] = decoded
        return decoded

    async def run_batch(
        self, query_name: str, arguments: list[dict[str, str]]
    ) -> list[dict[str, Any]]:
        """Read a set of identities with one real source request, without cache.

        Each template's predicates are ANDed, then the identities are ORed.
        The single-object limit is intentionally omitted: it would truncate a
        fleet. Callers validate cardinality independently for each identity.
        """
        if not arguments:
            return []
        query = self.queries[query_name]
        if query.filter_or is not None or not query.filters:
            raise ValueError("batch requires an identity template with AND filters")
        filters = []
        for identity in arguments:
            if any(
                _FORBIDDEN_IN_VALUE.search(str(value)) for value in identity.values()
            ):
                raise ValueError("a Livestatus argument cannot contain a line break")
            filters.extend(
                f"Filter: {self._substitute(item, identity)}" for item in query.filters
            )
            if len(query.filters) > 1:
                filters.append(f"And: {len(query.filters)}")
        if len(arguments) > 1:
            filters.append(f"Or: {len(arguments)}")
        lines = [
            f"GET {query.table}",
            f"Columns: {' '.join(query.columns)}",
            *filters,
            *(f"OrderBy: {item}" for item in query.order_by),
            *(
                f"{header}: {value.replace('$timeout_seconds', str(max(1, math.ceil(self.timeout_seconds))))}"
                for header, value in self.catalogue.headers.items()
            ),
            "",
            "",
        ]
        token = _REQUEST_CONTEXT.set((query_name + ":batch", uuid4().hex[:12]))
        try:
            rows = await self._request(lines)
            if not isinstance(rows, list):
                raise LivestatusError(
                    "Livestatus answered something that is not a list of rows"
                )
            try:
                return [dict(zip(query.columns, row, strict=True)) for row in rows]
            except (TypeError, ValueError) as exc:
                raise LivestatusError(
                    "Livestatus returned an unexpected column count"
                ) from exc
        finally:
            _REQUEST_CONTEXT.reset(token)

    async def run_scope(self, query_name: str, arguments: list[dict[str, str]]) -> list[dict[str, Any]]:
        """Fetch all declared Live columns for selected hosts in one source read.

        SQL execution has verified this is a pure identity template. The widened
        host scope is intentional; callers still select exact service identities.
        """
        query = self.queries[query_name]
        filters = tuple(item for item in query.filters if "$name" in item and "$service" not in item)
        if len(filters) != 1:
            raise ValueError("host scope requires one declared name predicate")
        # A short-lived reader reuses the transport semaphore, never the cache.
        scoped = replace(self, queries={query_name: replace(query, filters=filters, limit=None)})
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.max_concurrent)
        scoped._semaphore = self._semaphore
        return await scoped.run_batch(query_name, [{"name": name} for name in dict.fromkeys(item["name"] for item in arguments)])

    @staticmethod
    def _substitute(template: str, arguments: dict[str, str]) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in arguments:
                raise KeyError(f"missing Livestatus argument ${name}")
            return str(arguments[name])

        return re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*)", replace, template)

    async def request_lql(self, lines: list[str], *, request_id: str,
                          max_response_bytes: int, max_error_bytes: int) -> Any:
        """Send one validated direct GET, without catalogue lookup or graph hydration."""
        token = _REQUEST_CONTEXT.set(("query_livestatus", request_id))
        try:
            return await asyncio.wait_for(self._request(
                lines, max_response_bytes=max_response_bytes, max_error_bytes=max_error_bytes),
                timeout=self.timeout_seconds)
        finally:
            _REQUEST_CONTEXT.reset(token)

    async def _request(self, lines: list[str], *, max_response_bytes: int | None = None,
                       max_error_bytes: int = 4096) -> Any:
        """Log transport/framing measurements, keeping response content out of logs."""

        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.max_concurrent)
        payload = "\n".join(lines).encode()
        query, request_id = _REQUEST_CONTEXT.get()
        queued = perf_counter()
        async with self._semaphore:
            started = perf_counter()
            logger.debug(
                "TOPOLOGY2 transport started query=%s request_id=%s queue_s=%.3f "
                "request_bytes=%s timeout_s=%s socat_close_timeout_s=%s "
                "socat_inactivity_timeout_s=%s",
                query, request_id, started - queued, len(payload), self.timeout_seconds,
                self.socat_close_timeout_seconds, self.socat_inactivity_timeout_seconds,
            )
            try:
                process = await asyncio.create_subprocess_exec(
                    self.socat_binary, "-t", str(self.socat_close_timeout_seconds),
                    "-T", str(self.socat_inactivity_timeout_seconds),
                    "-", f"UNIX-CONNECT:{self.socket_path}",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError as exc:
                logger.error("TOPOLOGY2 transport spawn failed query=%s request_id=%s errno=%s",
                             query, request_id, exc.errno)
                raise
            try:
                stdout, stderr = await asyncio.wait_for(
                    (process.communicate(payload) if max_response_bytes is None else
                     _bounded_communicate(process, payload, max_response_bytes, max_error_bytes)),
                    timeout=self.timeout_seconds
                )
            except asyncio.CancelledError:
                # A cancelled request must not leave a socat client occupying
                # a Livestatus connection after its caller has stopped waiting.
                if process.returncode is None:
                    process.kill()
                await process.wait()
                raise
            except asyncio.TimeoutError as exc:
                process.kill()
                await process.wait()
                logger.error(
                    "TOPOLOGY2 transport timeout query=%s request_id=%s elapsed_s=%.3f "
                    "timeout_s=%s returncode=%s",
                    query, request_id, perf_counter() - started, self.timeout_seconds, process.returncode,
                )
                raise LivestatusError("Livestatus did not answer in time") from exc
            except Exception:
                if process.returncode is None:
                    process.kill()
                await process.wait()
                raise
        logger.info(
            "TOPOLOGY2 transport completed query=%s request_id=%s elapsed_s=%.3f "
            "queue_s=%.3f returncode=%s stdout_bytes=%s stderr_bytes=%s stderr_reason=%s "
            "timeout_s=%s socat_close_timeout_s=%s socat_inactivity_timeout_s=%s",
            query, request_id, perf_counter() - started, started - queued, process.returncode,
            len(stdout), len(stderr), _stderr_reason(stderr), self.timeout_seconds,
            self.socat_close_timeout_seconds, self.socat_inactivity_timeout_seconds,
        )
        if process.returncode:
            detail = _stderr_reason(stderr)
            raise LivestatusError(f"socat exited with {process.returncode}: {detail}")
        # fixed16 is an ASCII status/byte-count header, not part of the JSON.
        # Slice bytes before decoding: non-ASCII host and service names must
        # not change the advertised payload length.
        if len(stdout) < 16:
            logger.error(
                "TOPOLOGY2 protocol rejected query=%s request_id=%s stage=header_length "
                "expected_header_bytes=16 received_header_bytes=%s",
                query, request_id, len(stdout),
            )
            raise LivestatusError("Livestatus returned an incomplete response header")
        try:
            status_text, length_text = stdout[:16].decode("ascii").strip().split()
            status, length = int(status_text), int(length_text)
        except (ValueError, UnicodeDecodeError) as exc:
            logger.error("TOPOLOGY2 protocol rejected query=%s request_id=%s stage=header_format",
                         query, request_id)
            raise LivestatusError("Livestatus returned a malformed response header") from exc
        if length < 0:
            logger.error("TOPOLOGY2 protocol rejected query=%s request_id=%s stage=negative_length",
                         query, request_id)
            raise LivestatusError("Livestatus returned a negative response length")
        body = stdout[16:]
        logger.debug("TOPOLOGY2 response framed query=%s request_id=%s status=%s "
                     "declared_body_bytes=%s received_body_bytes=%s",
                     query, request_id, status, length, len(body))
        if len(body) != length:
            logger.error("TOPOLOGY2 protocol rejected query=%s request_id=%s stage=body_length "
                         "status=%s declared_body_bytes=%s received_body_bytes=%s",
                         query, request_id, status, length, len(body))
            raise LivestatusError(
                f"Livestatus returned an unexpected body length: expected {length}, got {len(body)}"
            )
        if status != 200:
            logger.error("TOPOLOGY2 protocol rejected query=%s request_id=%s stage=status status=%s",
                         query, request_id, status)
            message = f"Livestatus returned status {status}"
            if max_response_bytes is not None:
                # A direct language call needs the core diagnostic for repair.
                # Named collectors retain their existing payload-free failures.
                message += ": " + body[:max_error_bytes].decode("utf-8", errors="replace")
            raise LivestatusError(message, status=status)
        try:
            return json.loads(body)
        except (ValueError, UnicodeDecodeError) as exc:
            logger.error("TOPOLOGY2 protocol rejected query=%s request_id=%s stage=json "
                         "received_body_bytes=%s", query, request_id, len(body))
            raise LivestatusError("Livestatus did not answer with JSON") from exc


# Produce the reader described by the query catalogue.
def build_reader(socket_path: str, catalogue: dict[str, Any] | Catalogue,
                 *, declaration: Declaration | None = None, **options: Any) -> LivestatusReader:
    """Compile a complete query catalogue; accept the old query-only API as an adapter."""
    if not isinstance(catalogue, Catalogue):
        if "queries" not in catalogue:
            document = {**default_catalogue().document, "queries": catalogue}
        else:
            document = catalogue
        catalogue = compile_catalogue(document, declaration)
    return LivestatusReader(socket_path=socket_path, queries=dict(catalogue.queries), catalogue=catalogue, **options)
