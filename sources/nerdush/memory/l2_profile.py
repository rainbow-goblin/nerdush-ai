from __future__ import annotations

import json
import time

from redis.asyncio import Redis

from .sessions import SessionRepository


class L2ProfileStore:
    """Compact durable profile envelope built only from canonical runtime state.

    Stage 7 deliberately does not infer durable facts from live telemetry or raw
    conversation text.  It maintains navigation/session references and
    content-free execution provenance; a future structured synthesis profile can
    populate the bounded confirmed-fact fields without changing the outbox.
    """

    SCHEMA_VERSION = 1

    # Initialize L2ProfileStore from the supplied settings and collaborators.
    def __init__(self, redis: Redis, sessions: SessionRepository) -> None:
        self.redis = redis
        self.sessions = sessions

    # Produce key for conversation persistence.
    @staticmethod
    def _key(conversation_id: str) -> str:
        return f"nerdush:l2-profile:{conversation_id}"

    # Process update job.
    async def process_update_job(self, payload: dict[str, object]) -> None:
        thread_id = str(payload.get("thread_id", "")).strip()
        if not thread_id:
            raise ValueError("L2 profile job has no thread_id")
        meta = await self.sessions.metadata(thread_id)
        context = await self.sessions.load_context(thread_id)
        conversation_id = str(
            meta.get("conversation_id") or thread_id.rsplit(":", 1)[0]
        )
        key = self._key(conversation_id)
        previous_raw = await self.redis.get(key)
        try:
            previous = json.loads(previous_raw) if previous_raw else {}
        except (TypeError, json.JSONDecodeError):
            previous = {}
        if not isinstance(previous, dict):
            previous = {}
        session_refs = [
            str(item)
            for item in previous.get("session_refs", [])
            if str(item).strip()
        ]
        if thread_id not in session_refs:
            session_refs.append(thread_id)
        manifest = context.get("last_execution_manifest", {})
        if not isinstance(manifest, dict):
            manifest = {}
        profile = {
            "schema_version": self.SCHEMA_VERSION,
            "conversation_id": conversation_id,
            "session_refs": session_refs[-32:],
            "navigation": {
                "active_topic": str(context.get("active_topic", ""))[:120],
                "open_threads": list(context.get("open_threads", []))[-8:],
            },
            # These remain empty until a dedicated structured, provenance-aware
            # synthesis profile is activated. Never promote live telemetry by
            # deterministic guesswork.
            "confirmed_facts": list(previous.get("confirmed_facts", []))[:64],
            "constraints": list(previous.get("constraints", []))[:32],
            "decisions": list(previous.get("decisions", []))[:32],
            "last_execution_manifest": manifest,
            "updated_at": time.time(),
        }
        await self.redis.set(
            key,
            json.dumps(profile, ensure_ascii=False, sort_keys=True),
        )
