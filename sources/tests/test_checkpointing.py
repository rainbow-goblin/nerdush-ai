"""build_conversation_checkpointer wraps AsyncShallowRedisSaver with the TTL
this project actually wants (refresh-on-read, latest-only) and turns a
missing langgraph-checkpoint-redis install into a clear error instead of a
raw ImportError surfacing mid-request.
"""

from __future__ import annotations

import sys

import pytest
import redis.asyncio as redis_asyncio
from langgraph.checkpoint.redis.ashallow import AsyncShallowRedisSaver

from nerdush.config import ConversationSegmentSettings
from nerdush.memory.checkpointing import build_conversation_checkpointer


# Regression case: checkpointer is shallow with the configured ttl.
def test_checkpointer_is_shallow_with_the_configured_ttl() -> None:
    client = redis_asyncio.Redis()
    settings = ConversationSegmentSettings(checkpoint_ttl_minutes=42)

    saver = build_conversation_checkpointer(client, settings)

    assert isinstance(saver, AsyncShallowRedisSaver)
    assert saver.ttl_config == {"default_ttl": 42, "refresh_on_read": True}


# Regression case: missing dependency raises a clear runtime error.
def test_missing_dependency_raises_a_clear_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "langgraph.checkpoint.redis.ashallow", raising=False)
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.redis.ashallow", None)

    client = redis_asyncio.Redis()
    settings = ConversationSegmentSettings(checkpoint_ttl_minutes=1)

    with pytest.raises(RuntimeError, match="langgraph-checkpoint-redis"):
        build_conversation_checkpointer(client, settings)
