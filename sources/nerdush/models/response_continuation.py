"""Bound Responses continuation to one question and verified append-only input.

The OpenAI adapter plans a native SDK payload before serialization. HTTP hooks
only measure a counterfactual with the same encoder; they never alter streams,
headers or SDK-owned transports. Question history remains complete locally.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from nerdush.observability.llm_logging import current_model_call

CONTINUATION_METADATA = "nerdush.response_continuation"
CONTEXT_BODY_FIELDS = frozenset({"input", "messages", "previous_response_id", "conversation",
    "store", "stream", "truncation", "model", "instructions", "tools", "tool_choice", "text", "response_format"})
_question: ContextVar[ResponseContinuationState | None] = ContextVar(
    "nerdush_response_question", default=None)
_active: ContextVar[_Call | None] = ContextVar("nerdush_response_call", default=None)


def _hash(value: object) -> str:
    """Hash canonical JSON; unsupported values fail closed instead of using repr."""
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _message_hash(message: BaseMessage) -> str:
    """Keep provider-relevant fields and ignore the pipeline's local provenance."""
    return _hash({
        "type": message.type, "id": message.id, "name": message.name,
        "content": message.content,
        "additional_kwargs": {k: v for k, v in message.additional_kwargs.items()
                              if not k.startswith("nerdush_")},
        "response_id": message.response_metadata.get("id"),
        **({"tool_calls": message.tool_calls, "invalid_tool_calls": message.invalid_tool_calls}
           if isinstance(message, AIMessage) else {}),
        **({"tool_call_id": message.tool_call_id} if isinstance(message, ToolMessage) else {}),
    })


def _response_message_hash(message: AIMessage) -> str:
    """Match output independently of LangChain's post-callback agent label.

    Responses serialization removes the message-level name. Named agents add
    that local label after on_llm_end, while content, tool calls and provider
    identity must still match. Input-prefix hashes remain fully conservative.
    """
    return _message_hash(message.model_copy(update={"name": None}))


@dataclass(frozen=True, slots=True)
class _Input:
    """Retain hashes of a full SDK input, never its message contents."""

    identity: tuple[str, str, str]
    messages: tuple[str, ...]
    items: tuple[str, ...]
    parameters: str


@dataclass(frozen=True, slots=True)
class _Cursor:
    """Keep the last successful provider response only until the question ends."""

    input: _Input
    response_id: str
    response_message: str


@dataclass(slots=True)
class _Call:
    """Share one callback scope with copied async contexts and SDK retries."""

    state: ResponseContinuationState
    run_id: str
    identity: tuple[str, str, str]
    messages: tuple[BaseMessage, ...]
    message_hashes: tuple[str, ...]
    finished: bool = False
    snapshot: _Input | None = None
    full_payload: dict | None = None
    metadata: dict | None = None
    previous_used: bool = False


class ResponseContinuationState:
    """Own a single sequential chain for one interactive question."""

    def __init__(self) -> None:
        """Start without provider state; the first invocation must be complete."""
        self.cursor: _Cursor | None = None
        self.reason = "first_call"
        self.closed = False
        self.blocked = False
        self.active_runs: set[str] = set()
        self.failed_previous = False
        self.self_contained_replay = False
        self.rejected_base = False

    def rebase(self, reason: str) -> None:
        """Discard the previous response before retrying or changing input."""
        self.cursor = None
        self.reason = reason

    def close(self) -> None:
        """Erase provider state and disable inherited tasks at question exit."""
        self.closed = True
        self.rebase("question_finished")
        self.active_runs.clear()
        self.failed_previous = False
        self.self_contained_replay = False


@contextmanager
def response_continuation_scope(*, enabled: bool) -> Iterator[ResponseContinuationState | None]:
    """Give every request a fresh chain, including nested requests and failures."""
    state = ResponseContinuationState() if enabled else None
    token = _question.set(state)
    try:
        yield state
    finally:
        if state is not None:
            state.close()
        _question.reset(token)


def prepare_continuation_fallback(error: Exception) -> bool:
    """Retry a rejected controller-owned previous ID once as a full request.

    Only structured protocol errors naming the previous-response parameter or
    its missing-ID code qualify. Ordinary 400s, auth errors, rate limits and
    transport failures keep the existing provider retry/fallback policy.
    """
    state = _question.get()
    if state is None or state.closed or not state.failed_previous:
        return False
    body = getattr(error, "body", None)
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    if not isinstance(body, dict) or getattr(error, "status_code", None) not in {400, 404}:
        return False
    if body.get("param") != "previous_response_id" and body.get("code") not in {
        "previous_response_not_found", "previous_response_id_not_found", "response_not_found",
    }:
        return False
    state.failed_previous = False
    state.self_contained_replay = True
    state.rejected_base = True
    state.rebase("previous_response_rejected")
    return True


def _self_contained_items(items: list[dict]) -> list[dict]:
    """Replay text and function evidence without expired provider item lookups.

    Unencrypted reasoning cannot reconstruct hidden provider state. Omit that
    reference while retaining all messages, function arguments and tool results.
    Encrypted reasoning is independently replayable and keeps its required ID.
    """
    replay = []
    for item in items:
        if item.get("type") == "reasoning":
            if item.get("encrypted_content"):
                replay.append(dict(item))
            continue
        replay.append({key: value for key, value in item.items() if key != "id"})
    return replay


class ResponseContinuationCallback(BaseCallbackHandler):
    """Connect E0's call context to existing SDK clients without global state."""

    run_inline = True

    def __init__(self, *, profile: str, provider: str, model: str) -> None:
        """Bind identity only; question state is resolved at invocation time."""
        self.identity = profile, provider, model

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs) -> None:
        """Track E0 calls only; consultations and background summaries stay full."""
        state = _question.get()
        if state is None or state.closed or "model_call_index" not in current_model_call():
            return
        try:
            if len(messages) != 1:
                state.rebase("batch_unsupported")
                return
            batch = tuple(messages[0])
            hashes = tuple(_message_hash(message) for message in batch)
            if state.active_runs:
                # Do not choose a lineage by completion order when invocations
                # overlap. Remain in full-input mode for this question.
                state.blocked = True
                state.rebase("concurrent_model_calls")
            state.active_runs.add(str(run_id))
            state.failed_previous = False
            _active.set(_Call(state, str(run_id), self.identity, batch, hashes))
        except Exception:
            state.rebase("callback_state_unavailable")

    def _finish(self, run_id: object, response=None) -> None:
        """Commit only a successful measured response and invalidate copied scopes."""
        scope = _active.get()
        if scope is None or scope.finished or scope.run_id != str(run_id):
            return
        state = scope.state
        try:
            state.failed_previous = response is None and scope.previous_used
            if response is None:
                state.rebase("provider_error")
                return
            if state.closed or state.blocked or scope.snapshot is None:
                return
            message = response.generations[0][0].message
            identifier = message.response_metadata.get("id")
            if not isinstance(message, AIMessage) or not isinstance(identifier, str) or not identifier.startswith("resp_"):
                state.rebase("response_id_unavailable")
                return
            state.cursor = _Cursor(scope.snapshot, identifier, _response_message_hash(message))
            state.reason = "first_call"
        except Exception:
            state.rebase("callback_state_unavailable")
        finally:
            state.active_runs.discard(scope.run_id)
            scope.finished = True
            scope.messages = ()
            scope.full_payload = None
            _active.set(None)

    def on_llm_end(self, response, *, run_id, **kwargs) -> None:
        """Arm the next append-only invocation after a completed model response."""
        self._finish(run_id, response)

    def on_llm_error(self, error, *, run_id, **kwargs) -> None:
        """Clear uncertain provider state before the normal retry policy runs."""
        self._finish(run_id)


def _delta(scope: _Call, snapshot: _Input, items: list) -> tuple[list | None, str | None]:
    """Require unchanged logical and serialized prefixes plus the exact last output."""
    state, cursor = scope.state, scope.state.cursor
    if state.blocked:
        return None, "concurrent_model_calls"
    if cursor is None:
        return None, state.reason
    old = cursor.input
    if old.identity != snapshot.identity:
        return None, "model_changed"
    if old.parameters != snapshot.parameters:
        return None, "request_parameters_changed"
    count = len(old.messages)
    if len(snapshot.messages) <= count + 1:
        return None, "history_shortened_or_no_delta"
    if snapshot.messages[:count] != old.messages or snapshot.items[:len(old.items)] != old.items:
        return None, "history_changed"
    previous = scope.messages[count]
    if not isinstance(previous, AIMessage) or _response_message_hash(previous) != cursor.response_message:
        return None, "previous_output_changed"
    tail = scope.messages[count + 1:]
    if len(items) < len(old.items) + len(tail) + 1:
        return None, "serialized_delta_unsupported"
    previous_items = items[len(old.items):-len(tail)]
    if any("name" in item and item.get("type") != "function_call" for item in previous_items):
        # If an adapter starts serializing assistant names, they are no longer
        # local metadata. Keep the full request until that mapping is supported.
        return None, "serialized_previous_output_unsupported"
    delta = items[-len(tail):]
    for message, item in zip(tail, delta):
        if isinstance(message, ToolMessage) and isinstance(message.content, str):
            if item.get("type") != "function_call_output" or item.get("call_id") != message.tool_call_id:
                return None, "serialized_delta_unsupported"
        elif isinstance(message, HumanMessage) and isinstance(message.content, str):
            if item.get("role") != "user":
                return None, "serialized_delta_unsupported"
        else:
            # Future multimodal/custom/computer tool mappings need their own
            # verified serialization contract; retain full input meanwhile.
            return None, "delta_message_unsupported"
    return delta, None


def _input_text(item: dict) -> str | None:
    """Recognize only plain user text, never opaque or multimodal references."""
    if item.get("role") != "user":
        return None
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(isinstance(block, dict) and block.get("type") == "input_text"
                                         for block in content):
        return "".join(block.get("text", "") for block in content)
    return None


def plan_response_payload(payload: dict, *, endpoint: str, identity: str) -> dict:
    """Return native SDK parameters after verifying complete local replay input."""
    scope = _active.get()
    if scope is None or scope.finished or scope.state.closed or _question.get() is not scope.state:
        return payload
    from .reference_context import current_reference_scope, REFERENCE_MARKER
    original = payload
    scope.full_payload = None
    scope.snapshot = None
    scope.previous_used = False
    scope.metadata = {"full_body_bytes": None, "full_body_basis": "unavailable", "rebase_reason": None}
    reason = None
    try:
        items = payload.get("input")
        if "input" not in payload:
            reason = "endpoint_unsupported"
        elif payload.get("previous_response_id") or payload.get("conversation"):
            reason = "external_continuation"
        elif isinstance(payload.get("extra_body"), dict) and CONTEXT_BODY_FIELDS.intersection(payload["extra_body"]):
            # The SDK applies extra JSON after adapter serialization. Never
            # choose a lineage for caller-owned late context overrides.
            reason = "extra_body_context_override"
        elif payload.get("store") is False:
            reason = "storage_disabled"
        elif payload.get("stream"):
            reason = "streaming_unsupported"
        elif payload.get("truncation") == "auto":
            reason = "server_truncation_unsupported"
        elif not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
            reason = "input_shape_unsupported"
        elif any(item.get("type") not in {None, "message", "function_call", "function_call_output", "reasoning"}
                 for item in items):
            reason = "input_item_unsupported"
        else:
            if scope.state.self_contained_replay:
                items = _self_contained_items(items)
                payload = {**payload, "input": items}
            scope.full_payload = payload
            snapshot = _Input(scope.identity, scope.message_hashes,
                tuple(_hash(item) for item in items), _hash({"url": endpoint, "parameters": {
                    key: value for key, value in payload.items() if key != "input"}}))
            scope.snapshot = snapshot
            delta, reason = _delta(scope, snapshot, items)
            if delta is not None:
                payload = {**payload, "input": delta, "previous_response_id": scope.state.cursor.response_id}
                scope.previous_used = True
            else:
                reference = current_reference_scope()
                entry = reference.entries.get(identity) if reference else None
                if entry and not scope.state.blocked:
                    marked = [m for m in scope.messages if m.additional_kwargs.get("nerdush_context") == REFERENCE_MARKER]
                    positions = [i for i, item in enumerate(items) if _input_text(item) == reference.context.content]
                    if len(marked) == len(positions) == 1 and marked[0].content == reference.context.content:
                        payload = {**payload, "input": [item for i, item in enumerate(items) if i != positions[0]],
                                   "previous_response_id": entry["response_id"]}
                        scope.previous_used = True
                        reason = "reference_base"
        scope.metadata["rebase_reason"] = reason
        if reason and reason != "reference_base":
            scope.state.rebase(reason)
        return payload
    except Exception:
        scope.full_payload = None
        scope.snapshot = None
        scope.previous_used = False
        scope.metadata["rebase_reason"] = "continuation_preparation_failed"
        scope.state.rebase("continuation_preparation_failed")
        return original


def _request(request: Any) -> None:
    """Attach content-free comparison metadata without modifying the request."""
    scope = _active.get()
    if (scope is None or scope.finished or scope.state.closed or _question.get() is not scope.state
            or request.method != "POST"):
        return
    if not request.url.path.rstrip("/").endswith("/responses"):
        scope.state.rebase("endpoint_unsupported")
        return
    if scope.metadata is None:
        return
    metadata = dict(scope.metadata)
    try:
        if scope.full_payload is not None:
            counterfactual = {**json.loads(request.content), "input": scope.full_payload["input"]}
            counterfactual.pop("previous_response_id", None)
            full = type(request)(request.method, request.url, json=counterfactual)
            metadata.update(full_body_bytes=len(full.content), full_body_basis=(
                "native_sdk_self_contained_replay" if scope.state.self_contained_replay else "native_sdk_full_payload"))
        else:
            payload = json.loads(request.content)
            if not payload.get("previous_response_id") and not payload.get("conversation"):
                metadata.update(full_body_bytes=len(request.content), full_body_basis="sent_without_continuation")
    except Exception:
        pass
    request.extensions[CONTINUATION_METADATA] = metadata


async def _async_request(request: Any) -> None:
    """Use the same read-only observer for asynchronous native SDK transports."""
    _request(request)


def instrument_response_continuation_clients(model) -> bool:
    """Observe SDK-owned transports without replacing clients or request bytes."""
    attached = False
    for name, hook in (("root_client", _request), ("root_async_client", _async_request)):
        client = getattr(getattr(model, name, None), "_client", None)
        hooks = getattr(client, "event_hooks", None)
        if not isinstance(hooks, dict):
            continue
        registered = hooks.setdefault("request", [])
        if hook not in registered:
            registered.insert(0, hook)
        attached = True
    return attached
