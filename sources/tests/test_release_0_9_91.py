from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from nerdush.config import NlpRoutingSettings
from nerdush.routing.nlp_router import NlpRouter


# Set up the test scenario for startup router.
def _startup_router(resolver: AsyncMock) -> NlpRouter:
    router = NlpRouter(
        NlpRoutingSettings(
            compile_on_startup=False,
            supported_languages={"en"},
            # A retained old setting must no longer turn optional identity
            # enrichment into a process-wide startup failure.
            identity_index_startup_policy="fail",
        ),
        compiled_rules_file=Path("/unused/actions.v5.yml"),
        slot_validators={"asset_ref": AsyncMock(return_value=True)},
        asset_reference_resolver=resolver,
    )
    router._catalog_requires_guarded_slot = Mock(return_value=True)
    router._grammar_matcher_for = Mock()
    return router


# Regression case: missing identity index does not stop bot startup.
def test_missing_identity_index_does_not_stop_bot_startup() -> None:
    resolver = AsyncMock(
        return_value={
            "status": "unavailable",
            "error": "host_identity_index_unavailable",
            "authoritative_host_count": 0,
        }
    )
    router = _startup_router(resolver)

    asyncio.run(router.initialize())

    resolver.assert_awaited_once_with("")
    router._grammar_matcher_for.assert_called_once_with("en")


# Regression case: identity repository error does not stop bot startup.
def test_identity_repository_error_does_not_stop_bot_startup() -> None:
    resolver = AsyncMock(side_effect=ConnectionError("redis unavailable"))
    router = _startup_router(resolver)

    asyncio.run(router.initialize())

    resolver.assert_awaited_once_with("")
    router._grammar_matcher_for.assert_called_once_with("en")
