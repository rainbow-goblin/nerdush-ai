from __future__ import annotations

from dataclasses import dataclass

import redis.asyncio as redis

from nerdush.config import RedisSettings


@dataclass(slots=True)
class RedisClients:
    runtime: redis.Redis
    sessions: redis.Redis
    memory: redis.Redis
    vectors: redis.Redis
    checkpoints: redis.Redis

    # Build the requested value.
    @classmethod
    def build(cls, settings: RedisSettings) -> "RedisClients":
        return cls(
            runtime=redis.from_url(settings.url, db=settings.runtime_db, decode_responses=True),
            sessions=redis.from_url(settings.url, db=settings.session_db, decode_responses=True),
            memory=redis.from_url(settings.url, db=settings.memory_db, decode_responses=True),
            vectors=redis.from_url(settings.url, db=settings.vector_db, decode_responses=False),
            checkpoints=redis.from_url(
                settings.url, db=settings.checkpoint_db, decode_responses=False
            ),
        )

    # Produce ping for conversation persistence.
    async def ping(self) -> None:
        await self.runtime.ping()
        await self.sessions.ping()
        await self.memory.ping()
        await self.vectors.ping()
        await self.checkpoints.ping()

    # Close the requested value.
    async def close(self) -> None:
        await self.runtime.aclose()
        await self.sessions.aclose()
        await self.memory.aclose()
        await self.vectors.aclose()
        await self.checkpoints.aclose()
