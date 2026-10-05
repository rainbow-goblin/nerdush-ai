"""Request-scoped classifier diagnostics without extra model or evidence calls."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from nerdush.config import ClassifierLoggingSettings

from .llm_logging import current_request_id, redact_log_content

logger = logging.getLogger("nerdush.classifier")
_SECRET_KEY = re.compile(r"(?:api[_-]?key|authorization|token|password|secret)", re.IGNORECASE)
_JSON_SECRET = re.compile(
    r'("(?:[\w-]*?(?:api[_-]?key|authorization|token|password|secret)[\w-]*)"\s*:\s*)"(?:[^"\\]|\\.)*"',
    re.IGNORECASE,
)


class ClassifierDiagnostics:
    """Emit metadata independently of provider logging and optional bounded content."""

    def __init__(self, settings: ClassifierLoggingSettings) -> None:
        self.settings = settings
        # This child logger may emit DEBUG even when unrelated packages use INFO.
        logger.setLevel(settings.level)

    def _redact(self, value: Any) -> Any:
        """Redact secret-valued keys and reuse the provider logger's text redaction."""
        if isinstance(value, dict):
            return {
                str(key): "[REDACTED]" if _SECRET_KEY.search(str(key)) else self._redact(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self._redact(item) for item in value]
        if isinstance(value, str):
            value = _JSON_SECRET.sub(r'\1"[REDACTED]"', value)
            return redact_log_content(value, self.settings.max_content_chars)
        return value

    def emit(self, event: str, *, content: Any = None, error: bool = False, **metadata: Any) -> None:
        """Keep each line valid JSON; truncate content without truncating event metadata."""
        if not self.settings.enabled:
            return
        severity = logging.WARNING if error else logging.INFO
        if not logger.isEnabledFor(severity):
            return
        payload = {"event": event, "request_id": current_request_id(), **metadata}
        if self.settings.content and content is not None:
            safe = self._redact(content)
            text = json.dumps(safe, ensure_ascii=False, default=str)
            limit = self.settings.max_content_chars
            payload["content"] = safe if len(text) <= limit else {
                "preview": text[:limit], "truncated": True, "chars": len(text),
            }
        logger.log(severity, json.dumps(payload, ensure_ascii=False, default=str))
