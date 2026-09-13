"""Canonical host-locator resolution, shared across every tool cluster.

Extracted from build_agent_tools as the first step of splitting that
2645-line function into modules grouped by collector family (see
tests/test_agent_tool_visibility.py for the safety net this split must keep
passing). _host_locator was the one helper genuinely shared across multiple
future clusters -- Junos, topology, and inspect_infrastructure itself all
call it -- so it moves out before any single cluster does, rather than
being awkwardly owned by whichever cluster happened to move first.
"""

from __future__ import annotations

from typing import Literal


async def resolve_host_locator(
    topology_repository,
    host: str,
    *,
    backend: Literal["checkmk", "inventory"],
) -> tuple[str, str, dict[str, str] | None]:
    """Resolve every non-empty host input to a canonical backend locator."""

    requested = str(host or "").strip()
    if not requested or topology_repository is None:
        return requested, requested, None
    resolved = await topology_repository.resolve_host_identity(requested)
    if resolved.get("status") != "verified":
        return (
            "",
            "",
            {
                "error": str(resolved.get("error") or "host_identity_not_found"),
                "query": requested,
            },
        )
    canonical = str(resolved.get("canonical_name") or "").strip()
    locators = resolved.get("locators")
    locators = locators if isinstance(locators, dict) else {}
    locator = str(locators.get(f"{backend}_host") or "").strip()
    if not locator:
        return (
            "",
            "",
            {
                "error": f"{backend}_locator_unavailable",
                "canonical_host": canonical,
            },
        )
    return canonical, locator, None
