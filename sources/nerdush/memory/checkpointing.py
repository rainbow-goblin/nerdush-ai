from __future__ import annotations

from redis.asyncio import Redis

from nerdush.config import ConversationSegmentSettings


def build_conversation_checkpointer(
    redis: Redis, settings: ConversationSegmentSettings
):
    """Build the latest-only LangGraph state store for an active session.

    Durable conversation segments deliberately live outside this checkpointer.
    """

    try:
        from langgraph.checkpoint.redis.ashallow import AsyncShallowRedisSaver
    except ImportError as exc:  # pragma: no cover - deployment dependency guard
        raise RuntimeError(
            "conversation_segments requires langgraph-checkpoint-redis"
        ) from exc
    return AsyncShallowRedisSaver(
        redis_client=redis,
        ttl={
            "default_ttl": settings.checkpoint_ttl_minutes,
            "refresh_on_read": True,
        },
    )
