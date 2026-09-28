from __future__ import annotations

import asyncio
import fnmatch

from nerdush.config import TopologySettings
from nerdush.discovery.__main__ import (
    _delete_cleanup_keys,
    _matching_cleanup_keys,
)
from nerdush.topology.repository import TopologyRepository


class _Redis:
    # Initialize _Redis from the supplied settings and collaborators.
    def __init__(self, keys: set[str]) -> None:
        self.keys = keys

    # Scan iter.
    async def scan_iter(self, *, match: str):
        for key in sorted(self.keys):
            if fnmatch.fnmatchcase(key, match):
                yield key

    # Delete the requested value.
    async def delete(self, *keys: str) -> int:
        before = len(self.keys)
        self.keys.difference_update(keys)
        return before - len(self.keys)


# Regression case: cleanup selects only discovery owned namespaces.
def test_cleanup_selects_only_discovery_owned_namespaces() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> tuple[dict[str, list[str]], set[str], int]:
        settings = TopologySettings()
        prefix = settings.redis_prefix
        preserved = {
            "nerdush:session:conversation-1",
            "nerdush:semantic-cache:understand:row-1",
            "nerdush:persistence:outbox",
        }
        redis = _Redis(
            {
                f"{prefix}:current",
                f"{prefix}:generation:g1:graph",
                f"{prefix}:observation:r1:nmap",
                f"{prefix}:run:r1",
                "nerdush:network-discovery:nmap:v3:NET52:fast:192.168.55.1",
                *preserved,
            }
        )
        repository = TopologyRepository(redis, settings)
        groups = await _matching_cleanup_keys(redis, repository)
        removed = await _delete_cleanup_keys(redis, groups)
        return groups, redis.keys, removed

    groups, remaining, removed = asyncio.run(scenario())

    assert removed == 5
    assert {name: len(keys) for name, keys in groups.items()} == {
        "topology": 2,
        "discovery_runs": 2,
        "network_scan_cache": 1,
    }
    assert remaining == {
        "nerdush:session:conversation-1",
        "nerdush:semantic-cache:understand:row-1",
        "nerdush:persistence:outbox",
    }
