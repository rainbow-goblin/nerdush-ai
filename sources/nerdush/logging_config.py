from __future__ import annotations

import logging
import re


_SECRET_PATTERNS = (
    re.compile(r"(?i)(/bot)\d+:[A-Za-z0-9_-]+"),
    re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s\"']+"),
)


class SecretRedactionFilter(logging.Filter):
    """Redact transport credentials before any configured handler emits them."""

    # Filter the requested value.
    def filter(self, record: logging.LogRecord) -> bool:
        rendered = record.getMessage()
        for pattern in _SECRET_PATTERNS:
            rendered = pattern.sub(r"\1<redacted>", rendered)
        record.msg = rendered
        record.args = ()
        return True


# Configure logging.
def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(item, SecretRedactionFilter) for item in handler.filters):
            handler.addFilter(SecretRedactionFilter())
