"""Bounded, opt-in row evidence with context isolated between concurrent builds."""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

    from nerdush.config import Topology2LoggingSettings


@dataclass(frozen=True, slots=True)
class Options:
    """Keep the standalone graph package independent of application settings."""

    row_details: bool = True
    accepted_rows: bool = False
    row_values: bool = False
    max_value_chars: int = 256


_options = Options()
_context: ContextVar[tuple[str, str, str]] = ContextVar(
    "topology2_observation", default=("unknown", "", "")
)
_ROW_FIELDS = frozenset({
    "name", "index", "description", "alias", "phys_address", "port_type",
    "admin_status", "oper_status", "speed", "device", "address", "type",
    "prefixlength", "target", "gateway", "locator", "size", "form_factor",
    "bank_locator", "manufacturer", "part_number", "serial", "error_correction",
    "local_port", "neighbor_name", "neighbor_port", "neighbor_id", "neighbor_address",
    "fsnode", "product", "model", "model_name", "vendor", "version", "date",
    "uuid", "total_ram_usable", "cpus", "cores_per_cpu", "threads_per_cpu",
})


def configure(settings: Topology2LoggingSettings) -> None:
    """Apply validated diagnostic switches once at application startup."""

    global _options
    _options = Options(settings.row_details, settings.accepted_rows,
                       settings.row_values, settings.max_value_chars)


@contextmanager
def observation(*, host: str, asset: str = "", path: str = "") -> Iterator[None]:
    """Attach the host/branch to collector events and restore it even on errors."""

    token = _context.set((host, asset, path))
    try:
        yield
    finally:
        _context.reset(token)


def trace(component: str, source: str, row: int | None, key: Any,
          code: str, reason: str, values: Any = None, *, outcome: str = "rejected") -> None:
    """Explain a row decision without rendering arbitrary inventory objects.

    Only declared observational fields enter the optional value preview. Unknown
    objects are represented by their type, and every string is bounded separately.
    JSON encoding prevents row values from injecting additional log lines.
    """

    options = _options
    logger = logging.getLogger(f"nerdush.topology2.{component}")
    if (not options.row_details or not logger.isEnabledFor(logging.DEBUG)
            or (outcome in {"accepted", "excluded"} and not options.accepted_rows)):
        return
    host, asset, path = _context.get()
    selected = {name: value for name, value in values.items() if name in _ROW_FIELDS} if isinstance(values, dict) else {}
    fields: dict[str, Any] = {"value_types": {name: type(value).__name__ for name, value in selected.items()}}
    if options.row_values:
        fields["values"] = {
            name: value[:options.max_value_chars] if isinstance(value, str)
            else value if value is None or type(value) in {int, float, bool}
            else f"<{type(value).__name__}>"
            for name, value in selected.items()
        }
    logger.debug(
        "TOPOLOGY2 row decision host=%s asset=%s path=%s source=%s row=%s key=%s "
        "outcome=%s code=%s reason=%s details=%s",
        host, asset or "unassigned", path or source, source, row if row is not None else "pairs",
        json.dumps(key if isinstance(key, (str, int)) else None, ensure_ascii=False),
        outcome, code, json.dumps(reason, ensure_ascii=False),
        json.dumps(fields, ensure_ascii=False),
    )
