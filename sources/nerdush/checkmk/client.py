# Read-only Check_MK/Livestatus access for current monitoring evidence.

from __future__ import annotations

import asyncio
import json
import math
import re
from typing import Any


class LivestatusError(RuntimeError):
    pass


class LivestatusClient:
    """Asynchronous, read-only Check_MK Livestatus client using socat."""

    _IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    _ORDER_BY = re.compile(
        r"^[A-Za-z_][A-Za-z0-9_.]*(?:\s+(?:asc|desc))?$",
        re.IGNORECASE,
    )

    # Initialize LivestatusClient from the supplied settings and collaborators.
    def __init__(
        self,
        socket_path: str,
        timeout_seconds: float = 5.0,
        socat_binary: str = "socat",
        max_concurrent_queries: int = 4,
    ) -> None:
        if max_concurrent_queries < 1:
            raise ValueError("max_concurrent_queries must be positive")
        self.socket_path = socket_path
        self.timeout_seconds = timeout_seconds
        self.socat_binary = socat_binary
        self._query_semaphore = asyncio.Semaphore(max_concurrent_queries)

    async def query(
        self,
        table: str,
        columns: list[str],
        filters: list[str] | None = None,
        *,
        filter_or: int | None = None,
        limit: int | None = None,
        order_by: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return rows from a Livestatus table using bounded GET queries only."""
        self._validate_identifier(table, "table")
        for column in columns:
            self._validate_identifier(column, "column")
        if not columns:
            raise ValueError("At least one Livestatus column is required")
        filters = filters or []
        self._validate_header_values(filters, "filter")
        if filter_or is not None and not 2 <= filter_or <= len(filters):
            raise ValueError("filter_or must combine between 2 and len(filters) filters")
        if limit is not None and limit < 1:
            raise ValueError("Livestatus limit must be positive")
        order_by = order_by or []
        for expression in order_by:
            if not self._ORDER_BY.fullmatch(expression):
                raise ValueError(f"Invalid Livestatus OrderBy expression: {expression!r}")

        lines = [
            f"GET {table}",
            f"Columns: {' '.join(columns)}",
            *(f"Filter: {item}" for item in filters),
            *((f"Or: {filter_or}",) if filter_or is not None else ()),
            *(f"OrderBy: {item}" for item in order_by),
            *((f"Limit: {limit}",) if limit is not None else ()),
            f"Timelimit: {max(1, math.ceil(self.timeout_seconds))}",
            "OutputFormat: json",
            "ResponseHeader: fixed16",
            "",
            "",
        ]
        async with self._query_semaphore:
            rows = await self._request(lines)
        if not isinstance(rows, list):
            raise LivestatusError("Livestatus JSON response is not a list")
        try:
            return [dict(zip(columns, row, strict=True)) for row in rows]
        except (TypeError, ValueError) as exc:
            raise LivestatusError(
                "Livestatus returned a row with an unexpected column count"
            ) from exc

    async def stats(
        self,
        table: str,
        expressions: dict[str, str],
        filters: list[str] | None = None,
    ) -> dict[str, int | float]:
        """Return named Livestatus statistics without transferring object rows."""
        self._validate_identifier(table, "table")
        if not expressions:
            raise ValueError("At least one Livestatus statistic is required")
        self._validate_header_values(list(expressions.values()), "statistic")
        filters = filters or []
        self._validate_header_values(filters, "filter")
        lines = [
            f"GET {table}",
            *(f"Filter: {item}" for item in filters),
            *(f"Stats: {item}" for item in expressions.values()),
            f"Timelimit: {max(1, math.ceil(self.timeout_seconds))}",
            "OutputFormat: json",
            "ResponseHeader: fixed16",
            "",
            "",
        ]
        async with self._query_semaphore:
            rows = await self._request(lines)
        if (
            not isinstance(rows, list)
            or len(rows) != 1
            or not isinstance(rows[0], list)
            or len(rows[0]) != len(expressions)
        ):
            raise LivestatusError("Livestatus returned malformed statistics")
        return dict(zip(expressions, rows[0], strict=True))

    # Produce request for monitoring evidence.
    async def _request(self, lines: list[str]) -> Any:
        payload = "\n".join(lines).encode()
        process: asyncio.subprocess.Process | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                self.socat_binary,
                "-",
                f"UNIX-CONNECT:{self.socket_path}",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            response, stderr = await asyncio.wait_for(
                process.communicate(payload),
                timeout=self.timeout_seconds,
            )
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                process.kill()
                await process.communicate()
            raise
        except asyncio.TimeoutError as exc:
            if process is not None and process.returncode is None:
                process.kill()
                await process.communicate()
            raise LivestatusError(
                f"Livestatus query timed out after {self.timeout_seconds:g} seconds"
            ) from exc
        except OSError as exc:
            if process is not None and process.returncode is None:
                process.kill()
                await process.communicate()
            raise LivestatusError(f"Livestatus query failed: {exc}") from exc

        if process.returncode != 0:
            error = stderr.decode(errors="replace").strip()[:2048]
            detail = f": {error}" if error else ""
            raise LivestatusError(
                f"socat exited with status {process.returncode}{detail}"
            )

        if len(response) < 16:
            raise LivestatusError("Livestatus returned an incomplete response header")
        header = response[:16]
        status, length = self._parse_header(header)
        body = response[16 : 16 + length]
        if len(body) != length:
            raise LivestatusError(
                f"Livestatus returned an incomplete response body: "
                f"expected {length} bytes, received {len(body)}"
            )

        if status != 200:
            raise LivestatusError(
                f"Livestatus returned status {status}: "
                f"{body.decode(errors='replace')}"
            )
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise LivestatusError("Livestatus returned invalid JSON") from exc

    # Produce safe value for monitoring evidence.
    @staticmethod
    def safe_value(value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("Livestatus filter values cannot contain newlines")
        return value

    # Produce safe regex for monitoring evidence.
    @classmethod
    def safe_regex(cls, value: str) -> str:
        return re.escape(cls.safe_value(value))

    # Validate identifier.
    @classmethod
    def _validate_identifier(cls, value: str, kind: str) -> None:
        if not cls._IDENTIFIER.fullmatch(value):
            raise ValueError(f"Invalid Livestatus {kind}: {value!r}")

    # Validate header values.
    @classmethod
    def _validate_header_values(cls, values: list[str], kind: str) -> None:
        for value in values:
            if "\n" in value or "\r" in value:
                raise ValueError(
                    f"Livestatus {kind} expressions cannot contain newlines"
                )

    # Parse header.
    @staticmethod
    def _parse_header(header: bytes) -> tuple[int, int]:
        try:
            status_text, length_text = header.decode("ascii").strip().split()
            return int(status_text), int(length_text)
        except (ValueError, UnicodeDecodeError) as exc:
            raise LivestatusError(f"Malformed Livestatus response header: {header!r}") from exc
