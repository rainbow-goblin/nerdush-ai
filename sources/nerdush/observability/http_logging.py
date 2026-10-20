"""Content-free measurements of requests sent by existing model SDK clients."""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from contextvars import ContextVar
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

from .llm_logging import (
    current_model_call,
    current_request_id,
    record_llm_http_request,
)

logger = logging.getLogger("nerdush.llm")
_active_call: ContextVar[dict | None] = ContextVar("nerdush_http_call", default=None)
_REQUEST_METRICS = "nerdush.llm_http_metrics"


class LLMHTTPMetricsCallback(BaseCallbackHandler):
    """Expose only call identifiers to HTTP hooks, including shared SDK clients.

    This tiny callback runs inline so its context reaches the SDK task. The
    existing, potentially expensive prompt logging keeps its normal scheduling.
    An SDK client may be cached across models; hooks never own a model profile.
    """

    run_inline = True

    def __init__(self, *, profile: str, provider: str, model: str) -> None:
        self.profile, self.provider, self.model = profile, provider, model

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs) -> None:
        """Start one task-local measurement scope without retaining messages."""
        _active_call.set({
            "request_id": current_request_id(),
            "run_id": str(run_id),
            "profile": self.profile,
            "provider": self.provider,
            "model": self.model,
            **current_model_call(),
            "http_attempt": 0,
        })

    def _finish(self, run_id: object) -> None:
        """Invalidate the shared scope even when end runs in a copied context."""
        scope = _active_call.get()
        if scope is not None and scope.get("run_id") == str(run_id):
            # Async callback managers may complete in a copied Context. Mutate
            # the shared scope so inherited contexts also stop attributing HTTP
            # traffic to this invocation; ContextVar.set alone cannot do that.
            scope.clear()
            _active_call.set(None)

    def on_llm_end(self, response, *, run_id, **kwargs) -> None:
        """End the metadata scope after a successful model invocation."""
        self._finish(run_id)

    def on_llm_error(self, error, *, run_id, **kwargs) -> None:
        """End the metadata scope after a failed model invocation."""
        self._finish(run_id)


def _emit(event: str, fields: dict) -> None:
    """Emit only explicitly constructed metadata, never SDK objects or bodies."""
    try:
        logger.info(json.dumps({"event": event, **fields}, ensure_ascii=False))
    except Exception:
        return


def _request(request: Any) -> None:
    """Measure prepared JSON bytes without reading streams or changing a request."""
    scope = _active_call.get()
    if not scope or request.method != "POST":
        return
    path = request.url.path.rstrip("/")
    if path.endswith("/responses"):
        endpoint = "responses"
    elif path.endswith("/chat/completions"):
        endpoint = "chat_completions"
    else:
        return
    # Observability failures must not change the model's execution or retries.
    try:
        scope["http_attempt"] += 1
        fields = {**scope, "http_request_id": uuid.uuid4().hex, "endpoint": endpoint}
        try:
            body = request.content
        except Exception:
            # Streaming request bodies stay unread. Content-Length is not a
            # substitute for actually observed bytes.
            body = None
        fields.update({
            "http_body_bytes": len(body) if body is not None else None,
            "http_body_sha256": hashlib.sha256(body).hexdigest() if body is not None else None,
            "sent_input_items": None,
            "sent_item_references": None,
            "previous_response_id_present": None,
            "previous_response_id_sha256": None,
            "continuation_mode": "unmeasured",
            "rebase_reason": None,
            "full_body_bytes": None,
            "full_body_basis": "unavailable",
        })
        try:
            payload = json.loads(body) if body is not None else None
        except (ValueError, UnicodeDecodeError):
            payload = None
        if isinstance(payload, dict):
            previous = payload.get("previous_response_id")
            conversation = payload.get("conversation")
            items = payload.get("input" if endpoint == "responses" else "messages")
            fields["sent_input_items"] = len(items) if isinstance(items, list) else (
                1 if isinstance(items, str) else None
            )
            fields["sent_item_references"] = sum(
                isinstance(item, dict) and item.get("type") == "item_reference"
                for item in items
            ) if isinstance(items, list) else 0
            fields["previous_response_id_present"] = bool(previous)
            if isinstance(previous, str) and previous:
                fields["previous_response_id_sha256"] = hashlib.sha256(previous.encode()).hexdigest()
            fields["continuation_mode"] = (
                "previous_response" if previous else "conversation" if conversation else "full"
            )
            if not previous and not conversation:
                # Phase one measures the unshortened baseline actually sent by
                # the SDK. A continuation's counterfactual full body is unknown;
                # never substitute LangChain text sizes or invent a saving.
                fields["full_body_bytes"] = fields["http_body_bytes"]
                fields["full_body_basis"] = "sent_without_continuation"
        from nerdush.models.response_continuation import CONTINUATION_METADATA

        comparison = request.extensions.get(CONTINUATION_METADATA)
        if isinstance(comparison, dict):
            # Native planning supplied a complete SDK-payload comparison using
            # this request implementation's encoder, never prompt-text lengths.
            fields.update({key: comparison[key] for key in (
                "full_body_bytes", "full_body_basis", "rebase_reason"
            ) if key in comparison})
        request.extensions[_REQUEST_METRICS] = (time.monotonic(), fields)
        record_llm_http_request(
            body_bytes=fields["http_body_bytes"],
            full_body_bytes=fields["full_body_bytes"],
            continuation=fields["continuation_mode"] in {"previous_response", "conversation"},
        )
        _emit("llm_http_request", fields)
    except Exception as exc:
        _emit("llm_http_metrics_unavailable", {**scope, "error_type": type(exc).__name__})


def _response(response: Any) -> None:
    """Record status and header latency without consuming any response stream."""
    try:
        measurement = response.request.extensions.get(_REQUEST_METRICS)
        if measurement is None:
            return
        started, fields = measurement
        _emit("llm_http_response", {
            **fields,
            "status_code": response.status_code,
            "response_headers_ms": round((time.monotonic() - started) * 1000, 3),
        })
    except Exception:
        # The ordinary llm_end/llm_error events still report the model outcome.
        return


async def _async_request(request: Any) -> None:
    """Run the same metadata-only request hook on an asynchronous client."""
    _request(request)


async def _async_response(response: Any) -> None:
    """Run the same non-consuming response hook on an asynchronous client."""
    _response(response)


def instrument_chat_http_clients(model: Any) -> bool:
    """Attach idempotent hooks to SDK-owned clients without replacing them.

    Keep pooling, proxy/TLS settings, timeouts, retries and ownership unchanged.
    The OpenAI SDK exposes its prepared HTTPX client under ``_client``; if an
    unsupported adapter lacks it, leave that adapter untouched.
    """
    attached = False
    for root_name, request_hook, response_hook in (
        ("root_client", _request, _response),
        ("root_async_client", _async_request, _async_response),
    ):
        client = getattr(getattr(model, root_name, None), "_client", None)
        hooks = getattr(client, "event_hooks", None)
        if not isinstance(hooks, dict):
            continue
        for event, hook in (("request", request_hook), ("response", response_hook)):
            registered = hooks.setdefault(event, [])
            if hook not in registered:
                registered.append(hook)
        attached = True
    return attached
