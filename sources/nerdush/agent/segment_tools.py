from __future__ import annotations

import json
from datetime import datetime
from typing import Literal

from langchain.tools import ToolRuntime, tool

from nerdush.memory.conversation_segments import ConversationSegmentStore

from .runtime_context import AgentRuntimeContext


# Produce epoch for the agent's evidence workflow.
def _epoch(value: str | int | float | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


# Build conversation segment tools.
def build_conversation_segment_tools(store: ConversationSegmentStore) -> list:
    @tool
    async def search_conversation_segments(
        query: str,
        scope: Literal["current_session", "previous_sessions"] = "current_session",
        tags: list[str] | None = None,
        time_range: dict[str, str | int | float] | None = None,
        *,
        runtime: ToolRuntime[AgentRuntimeContext],
    ) -> str:
        """Search this user's archived conversation segments.

        Use when the compact catalog is insufficient. User/tenant identity is
        runtime-injected and cannot be selected by the model.
        """

        context = runtime.context
        if scope == "previous_sessions" and not context.allow_cross_session_memory:
            return "Previous-session retrieval is disabled by runtime policy."
        session_id = context.session_id if scope == "current_session" else None
        time_range = time_range or {}
        items = await store.search(
            " ".join([query, *(tags or [])]),
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            session_id=session_id,
            started_after=_epoch(time_range.get("from")),
            ended_before=_epoch(time_range.get("to")),
            tags=tags,
            limit=5,
        )
        return json.dumps(
            [json.loads(item.compact_prompt()) for item in items],
            ensure_ascii=False,
        )

    @tool
    async def get_conversation_segment(
        chunk_id: str,
        context_before: int = 0,
        context_after: int = 0,
        *,
        runtime: ToolRuntime[AgentRuntimeContext],
    ) -> str:
        """Get an archived segment and optionally adjacent segment passports."""

        context = runtime.context
        item = await store.get(chunk_id)
        if item is None:
            return "Conversation segment not found."
        if item.tenant_id != context.tenant_id or item.user_id != context.user_id:
            return "Conversation segment not found."
        if (
            item.session_id != context.session_id
            and not context.allow_cross_session_memory
        ):
            return "Conversation segment not found in the allowed session scope."
        transcript = await store.transcript(item.chunk_id)
        transcript_location = await store.transcript_location(item.chunk_id)
        transcript_rows: list[dict] = []
        transcript_chars = 0
        transcript_truncated = False
        for row in transcript:
            row_data = row.model_dump()
            row_chars = len(str(row_data.get("content", "")))
            if transcript_chars + row_chars > 32_000:
                transcript_truncated = True
                break
            transcript_rows.append(row_data)
            transcript_chars += row_chars
        adjacent = await store.session_chunks(
            context.tenant_id, context.user_id, item.session_id
        )
        low = max(1, item.chunk_no - min(max(context_before, 0), 3))
        high = item.chunk_no + min(max(context_after, 0), 3)
        neighbors = [
            json.loads(value.compact_prompt())
            for value in adjacent
            if low <= value.chunk_no <= high and value.chunk_id != item.chunk_id
        ]
        return json.dumps(
            {
                "passport": json.loads(item.compact_prompt()),
                "transcript": transcript_rows,
                "transcript_truncated": transcript_truncated,
                "transcript_ref": item.transcript_ref.model_dump(by_alias=True),
                "transcript_location": transcript_location,
                "adjacent_passports": neighbors,
                "derived_context": True,
            },
            ensure_ascii=False,
        )

    return [search_conversation_segments, get_conversation_segment]
