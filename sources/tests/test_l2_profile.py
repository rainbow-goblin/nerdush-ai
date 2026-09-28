import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.memory.l2_profile import L2ProfileStore


class _Redis:
    # Initialize _Redis from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    # Retrieve the requested value.
    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    # Set the requested value.
    async def set(self, key: str, value: str) -> None:
        self.values[key] = value


# Regression case: l2 update keeps only structured context and provenance.
def test_l2_update_keeps_only_structured_context_and_provenance() -> None:
    redis = _Redis()
    sessions = SimpleNamespace(
        metadata=AsyncMock(
            return_value={
                "conversation_id": "telegram:chat:user",
                "session_id": "sess",
            }
        ),
        load_context=AsyncMock(
            return_value={
                "active_topic": "Stage 7 persistence",
                "open_threads": [{"topic": "routing", "status": "paused"}],
                "last_execution_manifest": {
                    "tools": [{"name": "get_problem_services"}],
                    "evidence_ids": ["E1"],
                },
            }
        ),
    )
    store = L2ProfileStore(redis, sessions)

    asyncio.run(store.process_update_job({"thread_id": "telegram:chat:user:sess"}))

    profile = json.loads(redis.values["nerdush:l2-profile:telegram:chat:user"])
    assert profile["schema_version"] == 1
    assert profile["session_refs"] == ["telegram:chat:user:sess"]
    assert profile["navigation"]["active_topic"] == "Stage 7 persistence"
    assert profile["confirmed_facts"] == []
    assert profile["last_execution_manifest"]["evidence_ids"] == ["E1"]
    serialized = json.dumps(profile)
    assert "raw evidence" not in serialized
    assert "provider message" not in serialized
