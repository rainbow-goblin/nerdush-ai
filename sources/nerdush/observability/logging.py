"""Config-driven safe runtime logging and diagnostic switches."""

from __future__ import annotations

import json
import logging
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True, slots=True)
class DiagnosticPolicy:
    stage_events: bool = True
    timings: bool = True
    request_ids: bool = True
    model_usage: bool = True
    cache_usage: bool = True
    tool_calls: bool = True
    tool_arguments: bool = False
    tool_results: bool = False
    exception_tracebacks: bool = False
    user_text: bool = False
    model_payloads: bool = False
    understanding_details: bool = False
    payload_limit_chars: int = 2048


_POLICY = DiagnosticPolicy()


COMPONENT_LOGGERS = {
    "telegram": ("nerdush.transport.telegram", "nerdush.app.telegram"),
    "lifecycle": ("nerdush.turn.graph",),
    "memory": ("nerdush.memory", "nerdush.app.memory"),
    "nlp": ("nerdush.nlp",),
    "understanding": ("nerdush.turn.understanding", "nerdush.models.understanding"),
    "planning": ("nerdush.planning",),
    "execution": ("nerdush.engines", "nerdush.context", "nerdush.app.acquisition"),
    "tools": ("nerdush.tools",),
    "llm": ("nerdush.models",),
    "cache": ("nerdush.models.cache",),
    "validation": ("nerdush.turn.validation",),
    "delivery": ("nerdush.transport.telegram.delivery",),
}


_SENSITIVE_KEY_PARTS = (
    "api_key", "authorization", "community", "cookie", "credential",
    "passphrase", "password", "private_key", "secret", "token",
)
def safe_diagnostic_payload(value: object, *, limit: int | None = None) -> str:
    """Return bounded canonical JSON with recursively redacted sensitive fields."""
    def scrub(item):
        if type(item) is dict:
            return {
                str(key): "[REDACTED]" if any(part in str(key).casefold()
                                             for part in _SENSITIVE_KEY_PARTS)
                else scrub(child)
                for key, child in item.items()
            }
        if type(item) in (list, tuple):
            return [scrub(child) for child in item]
        if type(item) in (str, int, float, bool) or item is None:
            return item
        return f"<{type(item).__name__}>"

    encoded = json.dumps(scrub(value), sort_keys=True, ensure_ascii=False,
                         allow_nan=False, separators=(",", ":"))
    payload_limit = diagnostics().payload_limit_chars if limit is None else limit
    if len(encoded) <= payload_limit:
        return encoded
    return encoded[:payload_limit] + "...[TRUNCATED]"


def _safe_exception(exc_info) -> str:
    """Keep stack locations and exception type without exception message data."""
    frames = traceback.extract_tb(exc_info[2])
    lines = [f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}'
             for frame in frames]
    lines.append(exc_info[0].__name__)
    return "Traceback (most recent call last):\n" + "\n".join(lines)


class _TextFormatter(logging.Formatter):
    def formatException(self, exc_info):
        return _safe_exception(exc_info)


class _JsonFormatter(logging.Formatter):
    def formatException(self, exc_info):
        return _safe_exception(exc_info)

    def format(self, record):
        value = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            value["exception"] = self.formatException(record.exc_info)
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def configure_logging(value: dict) -> DiagnosticPolicy:
    """Apply the already-validated logging section from config.yml."""
    global _POLICY
    _POLICY = DiagnosticPolicy(**value["diagnostics"])
    handler = logging.StreamHandler()
    handler.setFormatter(_JsonFormatter() if value["format"] == "json" else
                         _TextFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, value["level"]))
    for component, names in COMPONENT_LOGGERS.items():
        configured = value["components"][component]
        level = logging.CRITICAL + 1 if configured == "OFF" else getattr(logging, configured)
        for name in names:
            logging.getLogger(name).setLevel(level)
    return _POLICY


def diagnostics() -> DiagnosticPolicy:
    return _POLICY
