"""One read-only LQL request with bounded transport and lossless tabular results."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime

from nerdush.config import LivestatusQuerySettings
from nerdush.observability import current_request_id
from nerdush.topology2.livestatus import LivestatusError, LivestatusReader

_GET = re.compile(r"GET ([A-Za-z_][A-Za-z0-9_]*)\Z")
_HEADER = re.compile(r"([A-Za-z][A-Za-z0-9]*): *(.*)\Z")
_TRANSPORT_HEADERS = {"OutputFormat", "ResponseHeader", "KeepAlive", "ColumnHeaders"}


def prepare_lql(query: str, settings: LivestatusQuerySettings) -> tuple[list[str], dict]:
    """Validate the read boundary, leaving table/column/expression semantics to the core."""
    if len(query.encode("utf-8")) > settings.max_query_bytes:
        raise ValueError("query_bytes_limit")
    query = query.replace("\r\n", "\n")
    if any(ord(char) < 32 and char not in "\n\t" for char in query):
        raise ValueError("LQL contains a forbidden control character")
    lines = query.strip("\n").split("\n")
    match = _GET.fullmatch(lines[0])
    if match is None:
        raise ValueError("Provide exactly one GET <table> request; COMMAND and batching are unavailable")
    output, headers, stats = [lines[0]], {}, []
    for line in lines[1:]:
        header = _HEADER.fullmatch(line)
        if header is None:
            raise ValueError("Each following line must be an LQL header; embedded requests/blank lines are unavailable")
        name, value = header.groups()
        headers[name] = value
        if name == "Stats":
            stats.append(value)
        if name not in _TRANSPORT_HEADERS and name != "Timelimit":
            output.append(line)
    requested_time = headers.get("Timelimit")
    timelimit = settings.timelimit_seconds
    if requested_time is not None:
        try:
            timelimit = min(timelimit, int(requested_time))
        except ValueError as exc:
            raise ValueError("Timelimit must be a positive integer in seconds") from exc
        if timelimit <= 0:
            raise ValueError("Timelimit must be a positive integer in seconds")
    observation_columns = []
    # Extra observation metadata must never change Stats grouping or aggregation.
    if match[1] in {"hosts", "services"} and not stats and "Columns" in headers:
        if "last_check" not in headers["Columns"].split():
            output = [line + " last_check" if line.startswith("Columns:") else line for line in output]
            observation_columns.append("last_check")
    # ColumnHeaders MUST follow Stats: the core resets that option when parsing Stats.
    output.extend([f"Timelimit: {timelimit}", "OutputFormat: json", "ResponseHeader: fixed16",
                   "KeepAlive: off", "ColumnHeaders: on", "", ""])
    return output, {"table": match[1], "stats": stats, "limit": headers.get("Limit"),
                    "order_by": headers.get("OrderBy"), "timelimit_seconds": timelimit,
                    "observation_columns": observation_columns}


class LivestatusQueryService:
    def __init__(self, socket_path: str, settings: LivestatusQuerySettings) -> None:
        self.settings = settings
        self.reader = LivestatusReader(
            socket_path=socket_path, socat_binary=settings.socat_binary,
            timeout_seconds=settings.timeout_seconds, max_concurrent=settings.max_concurrent_queries,
            socat_close_timeout_seconds=settings.socat_close_timeout_seconds,
            socat_inactivity_timeout_seconds=settings.socat_inactivity_timeout_seconds)

    async def query(self, query: str) -> dict:
        attempted_at = datetime.now(UTC).isoformat()
        try:
            lines, metadata = prepare_lql(query, self.settings)
            response = await self.reader.request_lql(
                lines, request_id=current_request_id(), max_response_bytes=self.settings.max_response_bytes,
                max_error_bytes=self.settings.max_error_bytes)
            if (not isinstance(response, list) or not response or not isinstance(response[0], list)
                    or not all(isinstance(key, str) for key in response[0])):
                raise LivestatusError("Livestatus returned no usable column headers")
            columns = response[0]
            if len(set(columns)) != len(columns):
                raise LivestatusError("Livestatus returned duplicate column names")
            rows = []
            for values in response[1:]:
                if not isinstance(values, list) or len(values) != len(columns):
                    raise LivestatusError("Livestatus returned a row with an unexpected column count")
                rows.append(dict(zip(columns, values, strict=True)))
            limit = metadata["limit"]
            # Do not claim fleet totals from Stats over a limited input. For lists
            # an exactly-full response cannot prove that no further matches exist.
            limited = limit is not None and (bool(metadata["stats"]) or len(rows) >= int(limit))
            return {"source": "livestatus", "query_language": "lql", "rows": rows,
                    "columns": columns, "display_columns": [key for key in columns if key not in metadata["observation_columns"]], "summaries": {},
                    "row_count": len(rows), "query_complete": not limited,
                    "observed_at": datetime.now(UTC).isoformat(), "attempted_at": attempted_at, "query": metadata,
                    "coverage": {"selection": "limited" if limited else "complete",
                                 "input_limit": limit, "stats": metadata["stats"]}, "issues": []}
        except asyncio.TimeoutError:
            return {"error": "Livestatus request deadline exceeded (including queue time)",
                    "source": "livestatus", "attempted_at": attempted_at, "query_complete": False}
        except (ValueError, LivestatusError, OSError) as exc:
            return {"error": str(exc), "status": getattr(exc, "status", None),
                    "source": "livestatus", "attempted_at": attempted_at, "query_complete": False}
