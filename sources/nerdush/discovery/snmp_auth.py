"""One exact-host authentication selector shared by probes and collectors.

Resolved credentials are transient, deliberately absent from their repr and
never included in observations, inventory files or diagnostic messages.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class SnmpAuth:
    community: str = field(repr=False)
    version: str
    port: int


class SnmpAuthError(RuntimeError):
    """A configured secret is unavailable; do not fall back silently."""


def select_snmp_auth(settings: Any, host: str = "") -> SnmpAuth:
    """Select an exact inventory identity, never an IP, suffix or fuzzy match."""
    configured = settings.snmp_community
    if isinstance(configured, dict):
        # Presence matters: null/empty exact entries must never use the default.
        selected = configured[host] if host in configured else configured.get("default")
    else:
        selected = configured  # Legacy scalar remains the global default.
    community = selected.get_secret_value() if hasattr(selected, "get_secret_value") else selected
    if not isinstance(community, str) or not community:
        raise SnmpAuthError("snmp_auth_secret_unavailable")
    return SnmpAuth(community=community, version=settings.snmp_version, port=settings.snmp_port)


def safe_snmp_error(error: Any, community: str) -> str:
    """Preserve transport diagnostics without reflecting a configured secret."""
    text = str(error)
    return text.replace(community, "<redacted>") if community else text
