"""resolve_host_locator no longer needs the whole 47-tool factory built just
to exercise it -- this is the concrete payoff of pulling it out of
build_agent_tools: one dependency (topology_repository), tested directly.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from nerdush.agent.host_locator import resolve_host_locator


# Regression case: empty host short circuits without a lookup.
@pytest.mark.asyncio
async def test_empty_host_short_circuits_without_a_lookup() -> None:
    repository = AsyncMock()
    canonical, locator, error = await resolve_host_locator(
        repository, "  ", backend="checkmk"
    )
    assert (canonical, locator, error) == ("", "", None)
    repository.resolve_host_identity.assert_not_called()


# Regression case: no repository returns the input unchanged.
@pytest.mark.asyncio
async def test_no_repository_returns_the_input_unchanged() -> None:
    canonical, locator, error = await resolve_host_locator(
        None, "node2", backend="checkmk"
    )
    assert (canonical, locator, error) == ("node2", "node2", None)


# Regression case: verified host returns the backend specific locator.
@pytest.mark.asyncio
async def test_verified_host_returns_the_backend_specific_locator() -> None:
    repository = AsyncMock()
    repository.resolve_host_identity.return_value = {
        "status": "verified",
        "canonical_name": "node2",
        "locators": {"checkmk_host": "node2.monitoring", "inventory_host": "node2"},
    }
    canonical, locator, error = await resolve_host_locator(
        repository, "Node2", backend="checkmk"
    )
    assert canonical == "node2"
    assert locator == "node2.monitoring"
    assert error is None


# Regression case: unverified host reports the identity error.
@pytest.mark.asyncio
async def test_unverified_host_reports_the_identity_error() -> None:
    repository = AsyncMock()
    repository.resolve_host_identity.return_value = {
        "status": "ambiguous",
        "error": "multiple_candidates",
    }
    canonical, locator, error = await resolve_host_locator(
        repository, "node2", backend="checkmk"
    )
    assert (canonical, locator) == ("", "")
    assert error == {"error": "multiple_candidates", "query": "node2"}


# Regression case: verified host missing the requested backend locator.
@pytest.mark.asyncio
async def test_verified_host_missing_the_requested_backend_locator() -> None:
    repository = AsyncMock()
    repository.resolve_host_identity.return_value = {
        "status": "verified",
        "canonical_name": "node2",
        "locators": {"inventory_host": "node2"},
    }
    canonical, locator, error = await resolve_host_locator(
        repository, "node2", backend="checkmk"
    )
    assert (canonical, locator) == ("", "")
    assert error == {"error": "checkmk_locator_unavailable", "canonical_host": "node2"}
