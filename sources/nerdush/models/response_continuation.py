"""Bound Responses continuation to one question and verified append-only input.

The SDK still prepares the complete request. Its HTTP hook can then replace
only the JSON input with a verified suffix and a response ID. The original byte
length is the measured counterfactual, not a prompt-text estimate. No transcript
or response ID is written to logs or persisted by this controller.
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
    original_hash: str | None = None
    replacement: bytes | None = None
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


def _body_bytes(payload: dict) -> bytes:
    """Serialize both full-replay and delta candidates with the same JSON encoder."""
    return json.dumps(payload, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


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
            scope.replacement = None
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


def _apply(request: Any, scope: _Call) -> None:
    """Apply a prepared plan and publish content-free comparison metadata."""
    if scope.replacement is not None:
        # Let the prepared request's own implementation encode the bytes. The
        # SDK may use HTTPX2 or a legacy HTTPX client; their stream base classes
        # are incompatible even though both expose the same request API.
        replacement = type(request)(request.method, request.url, content=scope.replacement)
        request.stream = replacement.stream
        request._content = scope.replacement
        request.headers["content-length"] = str(len(scope.replacement))
    request.extensions[CONTINUATION_METADATA] = dict(scope.metadata or {})


def _request(request: Any) -> None:
    """Shorten a complete, non-streaming Responses body only after all guards pass."""
    scope = _active.get()
    if scope is None or scope.finished or scope.state.closed or request.method != "POST":
        return
    if not request.url.path.rstrip("/").endswith("/responses"):
        scope.state.rebase("endpoint_unsupported")
        return
    if CONTINUATION_METADATA in request.extensions:
        return
    original_body = None
    original_headers, original_stream = request.headers.copy(), request.stream
    try:
        body = request.content
        original_body = body
        digest = hashlib.sha256(body).hexdigest()
        if scope.original_hash == digest and scope.metadata is not None:
            # SDK retries replay the same plan against the same previous ID.
            _apply(request, scope)
            return
        payload = json.loads(body)
        if not isinstance(payload, dict):
            scope.state.rebase("input_shape_unsupported")
            return
        scope.snapshot = None
        scope.replacement = None
        scope.original_hash = digest
        scope.previous_used = False
        external = bool(payload.get("previous_response_id") or payload.get("conversation"))
        scope.metadata = {
            "full_body_bytes": None if external else len(body),
            "full_body_basis": "unavailable" if external else "prepared_before_continuation",
            "rebase_reason": None,
        }
        reason = None
        items = payload.get("input")
        if external:
            reason = "external_continuation"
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
            # Opaque hosted-tool/item references cannot be reconstructed by this
            # controller if the provider's response state becomes unavailable.
            reason = "input_item_unsupported"
        else:
            full_body = body
            if scope.state.self_contained_replay:
                items = _self_contained_items(items)
                payload = {**payload, "input": items}
                full_body = _body_bytes(payload)
                scope.replacement = full_body
                scope.metadata.update(full_body_bytes=len(full_body),
                                      full_body_basis="prepared_self_contained_replay")
            snapshot = _Input(scope.identity, scope.message_hashes,
                              tuple(_hash(item) for item in items),
                              _hash({"url": str(request.url), "parameters": {
                                  key: value for key, value in payload.items() if key != "input"}}))
            scope.snapshot = snapshot
            delta, reason = _delta(scope, snapshot, items)
            if delta is not None:
                shortened = {**payload, "input": delta,
                             "previous_response_id": scope.state.cursor.response_id}
                replacement = _body_bytes(shortened)
                if len(replacement) < len(full_body):
                    scope.replacement = replacement
                    scope.previous_used = True
                else:
                    reason = "no_byte_reduction"
        scope.metadata["rebase_reason"] = reason
        if reason:
            scope.state.rebase(reason)
        _apply(request, scope)
    except Exception:
        # Fail closed even if committing a prepared replacement failed partway.
        # The original prepared stream has not reached the transport yet.
        if original_body is not None:
            request.stream = original_stream
            request._content = original_body
            request.headers = original_headers
        scope.metadata = {**(scope.metadata or {}),
                          "rebase_reason": "continuation_preparation_failed"}
        request.extensions[CONTINUATION_METADATA] = dict(scope.metadata)
        scope.snapshot = None
        scope.replacement = None
        scope.previous_used = False
        scope.state.rebase("continuation_preparation_failed")


async def _async_request(request: Any) -> None:
    """Apply the same complete-body guard to asynchronous SDK requests."""
    _request(request)


def instrument_response_continuation_clients(model) -> bool:
    """Register one hook before measurement without replacing SDK-owned clients."""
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
