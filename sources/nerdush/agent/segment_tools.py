"""Model-visible, read-only history navigation with runtime-injected scope."""

from __future__ import annotations

import base64
import json
import logging
import math
from datetime import datetime
from typing import Literal

from langchain.tools import ToolRuntime, tool

from nerdush.tool_runtime import current_tool_state, reserve_model_tool_call
from .runtime_context import AgentRuntimeContext

logger = logging.getLogger(__name__)


def _epoch(value):
    if value is None:
        return None
    return (
        int(value)
        if isinstance(value, (int, float))
        else int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    )


def _allowed(item, context):
    """The same user in another chat/topic is still outside the default scope."""
    conversation_id = context.thread_id.rsplit(":", 1)[0]
    return bool(
        item
        and item.tenant_id == context.tenant_id
        and item.user_id == context.user_id
        and item.conversation_id == conversation_id
        and (
            item.session_id == context.session_id or context.allow_cross_session_memory
        )
    )


def _budget(settings, requested=None):
    maximum = settings.continuity.transcript_page_tokens
    state = current_tool_state()
    if state is not None and state.model_input_available_tokens is not None:
        maximum = min(maximum, max(0, state.model_input_remaining_tokens - 256))
    return min(maximum, requested) if requested is not None else maximum


def _reserve(name, arguments):
    allowed, error = reserve_model_tool_call(name, arguments)
    return None if allowed else json.dumps({"error": error, "derived_context": True})


def _deliver(encoded, settings):
    """Claim the existing turn-wide result budget after asynchronous source reads."""
    state = current_tool_state()
    if state is not None and state.model_input_available_tokens is not None:
        cost = (
            math.ceil(len(encoded) / settings.chars_per_token)
            + settings.per_message_overhead_tokens
        )
        if cost > max(0, state.model_input_remaining_tokens - 128):
            return json.dumps(
                {"error": "history_result_budget_unavailable", "derived_context": True}
            )
        state.model_input_used_tool_tokens += cost
    return encoded


def _cursor_bound(item, kind):
    """Bind each history stream to its exact passport scope and revision."""
    return {
        "kind": kind,
        "identity": getattr(item, "chunk_id", item.session_id),
        "revision": item.revision,
        "hash": item.content_hash,
    }


def _page_offset(item, cursor, kind, total):
    offset = 0
    if cursor:
        try:
            decoded = json.loads(
                base64.b64decode(
                    cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
                )
            )
            if not isinstance(decoded, dict) or any(decoded.get(k) != v for k, v in _cursor_bound(item, kind).items()):
                raise ValueError("history_cursor_revision_or_scope_mismatch")
            offset = decoded["offset"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid_history_cursor") from exc
    if type(offset) is not int or not 0 <= offset <= total:
        raise ValueError("invalid_history_page_position")
    return offset


def _next_cursor(item, kind, offset, total):
    if offset >= total:
        return None
    return base64.urlsafe_b64encode(json.dumps(
        {**_cursor_bound(item, kind), "offset": offset}, separators=(",", ":")
    ).encode()).decode().rstrip("=")


def _event_page(item, cursor, max_tokens, chars_per_token):
    """Page semantic details independently of message-text pagination."""
    offset = _page_offset(item, cursor, "events", len(item.events))
    if not 0 <= offset <= len(item.events) or max_tokens < 256:
        raise ValueError("invalid_event_page_position_or_budget")
    rows, used = [], 512
    while offset < len(item.events):
        row = item.events[offset].model_dump(mode="json")
        cost = len(json.dumps(row, ensure_ascii=False))
        if used + cost > max_tokens * chars_per_token:
            if not rows:
                # Exact text remains in source messages; never claim this is full.
                row = {
                    "event_id": row["event_id"],
                    "kind": row["kind"],
                    "status": row["status"],
                    "message_refs": row["message_refs"],
                    "text_in_source_messages": True,
                }
                cost = len(json.dumps(row, ensure_ascii=False))
                if used + cost > max_tokens * chars_per_token:
                    raise ValueError("event_page_budget_too_small")
            else:
                break
        rows.append(row)
        used += cost
        offset += 1
    next_cursor = _next_cursor(item, "events", offset, len(item.events))
    return {
        "events": rows,
        "complete": next_cursor is None,
        "next_cursor": next_cursor,
        "revision": item.revision,
        "content_hash": item.content_hash,
        "derived_context": True,
    }


async def _reference_page(response, item, topology, cursor, maximum_chars, *, passport):
    """Page every retained reference, with explicit coverage even in previews."""
    refs = item.topology_refs
    start = _page_offset(item, cursor if passport else None, "topology_references", len(refs))
    rows = []

    def page():
        offset = start + len(rows)
        following = _next_cursor(item, "topology_references", offset, len(refs))
        coverage = {"total": len(refs), "returned": len(rows), "offset": start,
                    "complete": following is None, "view": "passport", "next_cursor": following}
        return {**response, "topology_references": list(rows), "topology_reference_coverage": coverage,
                **({"complete": following is None, "next_cursor": following,
                    "revision": item.revision, "content_hash": item.content_hash} if passport else {})}

    if len(json.dumps(page(), ensure_ascii=False)) > maximum_chars:
        raise ValueError("history_page_budget_too_small")
    for ref in refs[start:]:
        resolution = (await topology.resolve_history_reference(ref.model_dump(mode="json")) if topology else
                      {"status": "unavailable", "error": "topology_service_unavailable", "historical": True})
        row = {**ref.model_dump(mode="json"), "resolution": resolution}
        rows.append(row)
        if len(json.dumps(page(), ensure_ascii=False)) <= maximum_chars:
            continue
        rows.pop()
        if rows or not passport:
            break
        # A large candidate set must not make the exact archived reference
        # inaccessible. Mark omitted resolution details; never trim its identity.
        row["resolution"] = {key: resolution[key] for key in
                             ("status", "generation", "historical", "error") if key in resolution}
        row["resolution"].update(details_omitted=True, candidate_count=len(resolution.get("candidates", [])))
        rows.append(row)
        if len(json.dumps(page(), ensure_ascii=False)) > maximum_chars:
            raise ValueError("history_reference_budget_too_small; increase max_tokens")
    return page()


def build_conversation_segment_tools(
    store, sessions=None, session_passport_store=None, settings=None, topology=None
) -> list:
    """Extend the two existing entry points; no second search/read service."""
    from nerdush.config import ConversationSegmentSettings

    settings = (
        settings or getattr(store, "settings", None) or ConversationSegmentSettings()
    )
    sessions = sessions or getattr(store, "sessions", None)

    @tool
    async def search_conversation_segments(
        query: str,
        scope: Literal["current_session", "previous_sessions"] = "current_session",
        level: Literal["segments", "sessions"] = "segments",
        tags: list[str] | None = None,
        time_range: dict[str, str | int | float] | None = None,
        *,
        runtime: ToolRuntime[AgentRuntimeContext],
    ) -> str:
        """Find historical conversation passports and source-message ranges.

        Historical statements are context, not current infrastructure evidence
        or permission. Identity and chat/topic scope are supplied by the runtime.
        """
        error = _reserve(
            "search_conversation_segments",
            {"query": query, "scope": scope, "level": level},
        )
        if error:
            return error
        context = runtime.context
        if scope == "previous_sessions" and not context.allow_cross_session_memory:
            return "Previous-session retrieval is disabled by runtime policy."
        selected = session_passport_store if level == "sessions" else store
        if selected is None:
            return json.dumps({"error": "session_passport_search_unavailable"})
        time_range = time_range or {}
        items = await selected.search(
            " ".join([query, *(tags or [])]),
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            session_id=context.session_id if scope == "current_session" else None,
            exclude_session_id=context.session_id
            if scope == "previous_sessions"
            else None,
            conversation_id=context.thread_id.rsplit(":", 1)[0],
            started_after=_epoch(time_range.get("from")),
            ended_before=_epoch(time_range.get("to")),
            limit=settings.automatic_retrieval_k or 3,
        )
        items = [
            item
            for item in items
            if _allowed(item, context)
            and (scope != "previous_sessions" or item.session_id != context.session_id)
        ]
        maximum = _budget(settings)
        if maximum < 256:
            return json.dumps({"error": "history_search_budget_unavailable"})
        results, used = [], 256
        for item in items:
            row = json.loads(item.compact_prompt())
            cost = len(json.dumps(row, ensure_ascii=False))
            if used + cost > maximum * settings.chars_per_token:
                # A long merged narrative must not hide the source identifier.
                row = {
                    key: row[key]
                    for key in (
                        "chunk_id",
                        "session_id",
                        "message_refs",
                        "content_hash",
                        "archive_status",
                        "revision",
                    )
                    if key in row
                }
                row.update(
                    title=item.title[:80], preview_omitted=True, derived_context=True
                )
                cost = len(json.dumps(row, ensure_ascii=False))
                if used + cost > maximum * settings.chars_per_token:
                    break
            results.append(row)
            used += cost
        logger.info("SEGMENT_RETRIEVAL level=%s results=%s", level, len(results))
        return _deliver(
            json.dumps(
                {
                    "schema": "conversation-search/v2",
                    "results": results,
                    "scope": scope,
                    "level": level,
                    "derived_context": True,
                    "complete": len(results) == len(items),
                },
                ensure_ascii=False,
            ),
            settings,
        )

    @tool
    async def get_conversation_segment(
        chunk_id: str | None = None,
        session_id: str | None = None,
        view: Literal["messages", "events", "passport"] = "messages",
        from_seq: int | None = None,
        to_seq: int | None = None,
        cursor: str | None = None,
        max_tokens: int | None = None,
        context_before: int = 0,
        context_after: int = 0,
        *,
        runtime: ToolRuntime[AgentRuntimeContext],
    ) -> str:
        """Read a segment/session passport, events, or a page of exact source text.

        Follow next_cursor until complete. Large messages support continuation
        inside the message. Reading history never acquires infrastructure data.
        topology_reference_coverage describes the reference preview separately.
        Read view=passport and follow its cursor for all retained references;
        a partial preview cannot establish that a particular entity is absent.
        """
        error = _reserve(
            "get_conversation_segment",
            {
                "chunk_id": chunk_id,
                "session_id": session_id,
                "view": view,
                "cursor": cursor,
                "from_seq": from_seq,
                "to_seq": to_seq,
            },
        )
        if error:
            return error
        if bool(chunk_id) == bool(session_id):
            return json.dumps({"error": "choose_chunk_id_or_session_id"})
        context = runtime.context
        item = (
            await store.get(chunk_id)
            if chunk_id
            else await session_passport_store.get(session_id)
            if session_passport_store
            else None
        )
        if not _allowed(item, context):
            return "Conversation segment not found."
        maximum = _budget(settings, max_tokens)
        if maximum < 256:
            return json.dumps(
                {"error": "history_read_budget_unavailable", "derived_context": True}
            )
        try:
            if view == "events":
                response = _event_page(item, cursor, max(256, maximum - 384), settings.chars_per_token)
            elif view == "passport":
                response = json.loads(item.compact_prompt())
            else:
                if sessions is None:
                    return json.dumps({"error": "canonical_message_store_unavailable"})
                low = item.message_seq_from if from_seq is None else from_seq
                high = item.message_seq_to if to_seq is None else to_seq
                if not item.message_seq_from <= low <= high <= item.message_seq_to:
                    raise ValueError("message_range_outside_passport")
                response = await sessions.read_message_page(
                    item.thread_id,
                    from_seq=low,
                    to_seq=high,
                    cursor=cursor,
                    max_tokens=max(256, maximum - 384),
                    chars_per_token=settings.chars_per_token,
                    source_hash=item.content_hash,
                )
                logger.info(
                    "SEGMENT_TRANSCRIPT_READ view=%s complete=%s rows=%s",
                    view,
                    response["complete"],
                    len(response["messages"]),
                )
            # Neighbor passports are navigation only; source pages retain their own cursors.
            if chunk_id and (context_before or context_after):
                adjacent = await store.session_chunks(
                    context.tenant_id, context.user_id, item.session_id
                )
                response["adjacent_chunk_ids"] = [
                    p.chunk_id
                    for p in adjacent
                    if item.chunk_no - min(max(context_before, 0), 3)
                    <= p.chunk_no
                    <= item.chunk_no + min(max(context_after, 0), 3)
                    and p.chunk_id != item.chunk_id
                ]
            response["derived_context"] = True
            response["history_identity"] = {
                "chunk_id": chunk_id,
                "session_id": session_id,
            }
            response = await _reference_page(response, item, topology, cursor,
                maximum * settings.chars_per_token, passport=view == "passport")
            encoded = json.dumps(response, ensure_ascii=False)
            return _deliver(encoded, settings)
        except (ValueError, RuntimeError) as exc:
            return json.dumps({"error": str(exc), "derived_context": True})

    return [search_conversation_segments, get_conversation_segment]
