from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, get_args

if TYPE_CHECKING:
    from nerdush.config import Topology2LoggingSettings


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
def configure_logging(level: str, *, topology2: Topology2LoggingSettings | None = None) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(item, SecretRedactionFilter) for item in handler.filters):
            handler.addFilter(SecretRedactionFilter())
    configure_topology2_logging(topology2)


def configure_topology2_logging(settings: Topology2LoggingSettings | None = None) -> None:
    """Set only topology2 levels; child DEBUG records can propagate to root handlers."""

    from nerdush.config import Topology2LogComponent, Topology2LoggingSettings
    from nerdush.topology2.diagnostics import configure

    settings = settings or Topology2LoggingSettings()
    package = logging.getLogger("nerdush.topology2")
    package.setLevel(settings.level)
    # Clear previous overrides so reconfiguration cannot leave stale DEBUG levels.
    for component in get_args(Topology2LogComponent):
        logging.getLogger(f"nerdush.topology2.{component}").setLevel(
            settings.components.get(component, "NOTSET")
        )
    configure(settings)
