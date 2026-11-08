from __future__ import annotations

import json
import hashlib
import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Iterator, Any

from langchain_core.callbacks import BaseCallbackHandler

from nerdush.config import LLMLoggingSettings
from nerdush.prompts import prompt_component

logger = logging.getLogger("nerdush.llm")

_request_id: ContextVar[str] = ContextVar("nerdush_llm_request_id", default="-")
_usage: ContextVar["LLMTokenUsage | None"] = ContextVar(
    "nerdush_llm_usage", default=None
)
_prompt_components: ContextVar[tuple[dict, ...]] = ContextVar(
    "nerdush_prompt_components", default=()
)
_model_call: ContextVar[dict[str, int]] = ContextVar("nerdush_model_call", default={})

HTTP_USAGE_COUNTERS = (
    "http_requests", "http_measured_requests", "http_body_bytes",
    "http_full_baseline_requests", "http_full_body_bytes", "http_continuation_requests",
)


@contextmanager
def model_call_context(**fields: int) -> Iterator[None]:
    """Correlate SDK HTTP attempts and callback events with the existing E0 call."""
    token = _model_call.set(dict(fields))
    try:
        yield
    finally:
        _model_call.reset(token)


def current_model_call() -> dict[str, int]:
    """Return a copy of the current call's content-free correlation fields."""
    return dict(_model_call.get())


@contextmanager
def prompt_component_context(components: list[dict]) -> Iterator[None]:
    """Keep assembly provenance request-local across tool loops and provider retries."""
    token = _prompt_components.set(tuple(components))
    try:
        yield
    finally:
        _prompt_components.reset(token)


_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(bearer\s+)[^\s]+"),
    re.compile(r"(?i)\b(api[_-]?key|token|password|secret)\b(\s*[:=]\s*)[^\s,;]+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bfw_[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{20,}\b"),
)


# Produce llm request context for request diagnostics.
@contextmanager
def llm_request_context(request_id: str) -> Iterator[None]:
    token = _request_id.set(request_id)
    usage_token = _usage.set(LLMTokenUsage())
    try:
        yield
    finally:
        _usage.reset(usage_token)
        _request_id.reset(token)


# Build the current request id from the available state.
def current_request_id() -> str:
    return _request_id.get()


@dataclass(slots=True)
class LLMTokenUsage:
    """Provider token counters accumulated for one interactive request."""

    calls: int = 0
    prompt_tokens: int = 0
    cached_prompt_tokens: int = 0
    cache_write_prompt_tokens: int = 0
    cache_write_measured_calls: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    last_prompt_tokens: int = 0
    last_cached_prompt_tokens: int = 0
    last_cache_write_prompt_tokens: int | None = None
    last_completion_tokens: int = 0
    last_total_tokens: int = 0
    last_model: str = ""
    stable_prompt_bytes: int = 0
    dynamic_prompt_bytes: int = 0
    last_stable_prompt_bytes: int = 0
    last_dynamic_prompt_bytes: int = 0
    prompt_size_measured_calls: int = 0
    http_requests: int = 0
    http_measured_requests: int = 0
    http_body_bytes: int = 0
    http_full_baseline_requests: int = 0
    http_full_body_bytes: int = 0
    http_continuation_requests: int = 0
    delegation_usage: dict[str, dict[str, int | str]] = field(default_factory=dict)

    # Add the requested value.
    def add(
        self,
        usage: object,
        *,
        model: str = "",
        profile: str = "",
        prompt_sizes: tuple[int, int] | None = None,
    ) -> None:
        normalized = _normalize_usage(usage)
        if not normalized:
            return
        prompt = normalized["prompt_tokens"]
        cached = min(prompt, normalized["cached_prompt_tokens"])
        completion = normalized["completion_tokens"]
        total = normalized["total_tokens"] or prompt + completion
        self.calls += 1
        self.prompt_tokens += prompt
        self.cached_prompt_tokens += cached
        cache_write = normalized["cache_write_prompt_tokens"]
        self.last_cache_write_prompt_tokens = cache_write
        if cache_write is not None:
            self.cache_write_prompt_tokens += cache_write
            self.cache_write_measured_calls += 1
        self.completion_tokens += completion
        self.total_tokens += total
        self.last_prompt_tokens = prompt
        self.last_cached_prompt_tokens = cached
        self.last_completion_tokens = completion
        self.last_total_tokens = total
        if prompt_sizes is not None:
            stable, dynamic = prompt_sizes
            self.prompt_size_measured_calls += 1
            self.stable_prompt_bytes += stable
            self.dynamic_prompt_bytes += dynamic
            self.last_stable_prompt_bytes = stable
            self.last_dynamic_prompt_bytes = dynamic
        else:
            self.last_stable_prompt_bytes = 0
            self.last_dynamic_prompt_bytes = 0
        if model:
            self.last_model = model
        if profile.startswith("delegated-final:"):
            level = profile.removeprefix("delegated-final:").split(":", 1)[0]
            key = f"{level}|{model or 'unknown'}"
            bucket = self.delegation_usage.setdefault(
                key,
                {
                    "level": level,
                    "model": model,
                    "calls": 0,
                    "prompt_tokens": 0,
                    "cached_prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                },
            )
            bucket["calls"] = int(bucket["calls"]) + 1
            bucket["prompt_tokens"] = int(bucket["prompt_tokens"]) + prompt
            bucket["cached_prompt_tokens"] = (
                int(bucket["cached_prompt_tokens"]) + cached
            )
            bucket["completion_tokens"] = int(bucket["completion_tokens"]) + completion
            bucket["total_tokens"] = int(bucket["total_tokens"]) + total

    # Produce as dict for request diagnostics.
    def as_dict(self) -> dict[str, object]:
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "cached_prompt_tokens": self.cached_prompt_tokens,
            "cache_write_prompt_tokens": self.cache_write_prompt_tokens,
            "cache_write_measured_calls": self.cache_write_measured_calls,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "last_prompt_tokens": self.last_prompt_tokens,
            "last_cached_prompt_tokens": self.last_cached_prompt_tokens,
            "last_cache_write_prompt_tokens": self.last_cache_write_prompt_tokens,
            "last_completion_tokens": self.last_completion_tokens,
            "last_total_tokens": self.last_total_tokens,
            "last_model": self.last_model,
            "stable_prompt_bytes": self.stable_prompt_bytes,
            "dynamic_prompt_bytes": self.dynamic_prompt_bytes,
            "last_stable_prompt_bytes": self.last_stable_prompt_bytes,
            "last_dynamic_prompt_bytes": self.last_dynamic_prompt_bytes,
            "prompt_size_measured_calls": self.prompt_size_measured_calls,
            **{name: getattr(self, name) for name in HTTP_USAGE_COUNTERS},
            "delegation_usage": {
                key: dict(value) for key, value in self.delegation_usage.items()
            },
        }


# Produce number for request diagnostics.
def _number(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


# Normalize usage.
def _normalize_usage(usage: object) -> dict[str, int | None] | None:
    if not isinstance(usage, dict):
        return None
    details = {}
    for name in ("input_token_details", "input_tokens_details", "prompt_tokens_details"):
        part = usage.get(name)
        if isinstance(part, dict):
            details.update(part)
    prompt = _number(usage.get("prompt_tokens", usage.get("input_tokens")))
    completion = _number(usage.get("completion_tokens", usage.get("output_tokens")))
    cached = _number(
        details.get(
            "cached_tokens",
            details.get("cache_read", details.get("cache_read_input_tokens")),
        )
    )
    total = _number(usage.get("total_tokens"))
    if not prompt and not completion and not total:
        return None
    return {
        "prompt_tokens": prompt,
        "cached_prompt_tokens": cached,
        "cache_write_prompt_tokens": next(
            (_number(details[name]) for name in ("cache_write_tokens", "cache_creation", "cache_write")
             if name in details and details[name] is not None), None
        ),
        "completion_tokens": completion,
        "total_tokens": total,
    }


# Record llm usage.
def record_llm_usage(
    usage: object,
    *,
    model: str = "",
    profile: str = "",
    prompt_sizes: tuple[int, int] | None = None,
) -> None:
    current = _usage.get()
    if current is not None:
        current.add(usage, model=model, profile=profile, prompt_sizes=prompt_sizes)


# Produce current llm usage for request diagnostics.
def current_llm_usage() -> dict[str, object]:
    current = _usage.get()
    return current.as_dict() if current is not None else LLMTokenUsage().as_dict()


def record_llm_http_request(
    *, body_bytes: int | None, full_body_bytes: int | None, continuation: bool,
) -> None:
    """Accumulate actual HTTP attempts separately from successful model calls."""
    usage = _usage.get()
    if usage is None:
        return
    usage.http_requests += 1
    if body_bytes is not None:
        usage.http_measured_requests += 1
        usage.http_body_bytes += body_bytes
    if full_body_bytes is not None:
        usage.http_full_baseline_requests += 1
        usage.http_full_body_bytes += full_body_bytes
    usage.http_continuation_requests += int(continuation)


# Redact log content.
def redact_log_content(value: str, limit: int | None) -> str:
    return _redact(value, limit)


# Redact the requested value.
def _redact(value: str, limit: int | None) -> str:
    text = re.sub(r'data:image/[^;,\s]+;base64,[A-Za-z0-9+/=]+', '[IMAGE REDACTED]', value)
    text = re.sub(r'(["\']base64["\']\s*:\s*["\'])[A-Za-z0-9+/=]+', r'\1[IMAGE REDACTED]', text)
    # Credential values inside JSON may contain whitespace and escaped quotes.
    text = re.sub(
        r'(?i)("(?:api[_-]?key|token|password|secret|access_token|authorization)"\s*:\s*")((?:\\.|[^"\\])*)(")',
        lambda match: match[1] + "[REDACTED]" + match[3],
        text,
    )
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            text = pattern.sub(r"\1\2[REDACTED]", text)
        elif pattern.groups == 1:
            text = pattern.sub(r"\1[REDACTED]", text)
        else:
            text = pattern.sub("[REDACTED]", text)
    if limit is not None and len(text) > limit:
        return text[:limit] + f"...[truncated {len(text) - limit} chars]"
    return text


def redact_log_value(value: Any, limit: int | None, *, key: str = "") -> Any:
    """Preserve diagnostic structures while masking credentials at every depth."""
    if isinstance(value, str):
        if key.lower().replace("-", "_") in {
            "base64",
            "api_key",
            "apikey",
            "token",
            "access_token",
            "refresh_token",
            "password",
            "secret",
            "authorization",
            "proxy_authorization",
            "cookie",
            "set_cookie",
        }:
            return "[REDACTED]"
        return _redact(value, limit)
    if isinstance(value, dict):
        return {
            str(k): redact_log_value(v, limit, key=str(k)) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_log_value(item, limit) for item in value]
    if isinstance(value, type) and hasattr(value, "model_json_schema"):
        return redact_log_value(value.model_json_schema(), limit)
    if hasattr(value, "model_dump"):
        return redact_log_value(value.model_dump(mode="json"), limit)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    # Do not serialize arbitrary reprs: SDK/client objects can contain credentials.
    return {"object_type": f"{type(value).__module__}.{type(value).__qualname__}"}


def _system_text(message: object) -> str:
    """Read text blocks without changing the provider's actual message structure."""
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return (
        "".join(block.get("text", "") for block in content if isinstance(block, dict))
        if isinstance(content, list)
        else ""
    )


def prompt_log_fields(
    messages: list[list[object]], invocation_params: dict, settings: LLMLoggingSettings
) -> dict:
    """Capture the final LangChain model input, including bound tool/schema options.

    This is a model-boundary snapshot, not an HTTP wire dump. Authentication,
    SDK internals and the provider's internal transformations are not serialized.
    Full mode has no text limit; all modes preserve request correlation and
    assembly hashes. Original hashes describe pre-redaction input bytes.
    """
    fields: dict[str, Any] = {"verbosity": settings.effective_verbosity}
    fields["message_manifest"] = [
        [
            {
                "index": index,
                "type": type(message).__name__,
                "utf8_bytes": _prompt_content_bytes(message),
                "content_sha256": hashlib.sha256(
                    _message_text(message).encode()
                ).hexdigest(),
            }
            for index, message in enumerate(batch)
        ]
        for batch in messages
    ]
    components = [dict(item) for item in _prompt_components.get()]
    system_parts = [
        item["content"] for item in components if item.get("section") == "system"
    ]
    system = (
        _system_text(messages[0][0])
        if messages and messages[0] and type(messages[0][0]).__name__ == "SystemMessage"
        else ""
    )
    prefix = "\n\n".join(system_parts)
    matches = bool(prefix and system.startswith(prefix))
    fields["component_trace_matches_system_prefix"] = matches
    if matches and system[len(prefix) :].strip():
        components.append(
            {
                **prompt_component(
                    "runtime_identity_and_static_prefix",
                    system[len(prefix) :].lstrip("\n"),
                ),
                "section": "system_suffix",
            }
        )
    actual_text = [_system_text(message) for batch in messages for message in batch]
    for item in components:
        item["present_in_messages"] = any(
            item.get("content", "") in text for text in actual_text
        )
    if settings.log_content:
        fields["messages"] = [
            [
                redact_log_value(
                    {
                        **(
                            message.model_dump(mode="json")
                            if hasattr(message, "model_dump")
                            else {}
                        ),
                        "type": type(message).__name__,
                        "content": getattr(message, "content", ""),
                    },
                    settings.content_limit,
                )
                for message in batch
            ]
            for batch in messages
        ]
        fields["invocation_params"] = redact_log_value(
            invocation_params, settings.content_limit
        )
        fields["prompt_components"] = redact_log_value(
            components, settings.content_limit
        )
    else:
        fields["prompt_components"] = [
            {k: v for k, v in item.items() if k != "content"} for item in components
        ]
        fields["invocation_parameter_names"] = sorted(invocation_params)
    return fields


# Format the message text from message.
def _message_text(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, default=str)


def _prompt_content_bytes(message: object) -> int:
    """Measure UTF-8 content, excluding transport and message framing."""

    content = getattr(message, "content", "")
    if isinstance(content, str):
        return len(content.encode("utf-8"))
    if isinstance(content, list):
        return sum(
            len(block["text"].encode("utf-8"))
            if isinstance(block, dict) and isinstance(block.get("text"), str)
            else len(json.dumps(block, ensure_ascii=False, default=str).encode("utf-8"))
            for block in content
        )
    return len(json.dumps(content, ensure_ascii=False, default=str).encode("utf-8"))


def _prompt_sizes(messages: list[list[object]], profile: str) -> tuple[int, int]:
    """The leading system prompt is stable; a frozen segment catalog is too.

    The understand vocabulary and host catalog are generated for each request,
    so only its leading system message qualifies as stable here. Provider cache
    hits can also include the transcript; these bytes do not predict cache hits.
    """

    stable = dynamic = 0
    for batch in messages:
        in_prefix = True
        for index, message in enumerate(batch):
            is_static = (index == 0 and type(message).__name__ == "SystemMessage") or (
                in_prefix and type(message).__name__ == "SystemMessage"
            )
            size = _prompt_content_bytes(message)
            if is_static:
                stable += size
            else:
                dynamic += size
                in_prefix = False
    return stable, dynamic


class LLMLoggingCallback(BaseCallbackHandler):
    """Structured logging for every chat-model call created by ModelRegistry."""

    # Initialize LLMLoggingCallback from the supplied settings and collaborators.
    def __init__(
        self,
        *,
        profile: str,
        provider: str,
        model: str,
        settings: LLMLoggingSettings,
    ) -> None:
        self.profile = profile
        self.provider = provider
        self.model = model
        self.settings = settings
        self._started: dict[str, float] = {}
        self._prompt_sizes: dict[str, tuple[int, int]] = {}

    # Emit the requested value.
    def _emit(self, level: int, event: str, **fields: object) -> None:
        if not self.settings.enabled:
            return
        logger.log(
            level,
            json.dumps(
                {
                    "event": event,
                    "request_id": _request_id.get(),
                    "profile": self.profile,
                    "provider": self.provider,
                    "model": self.model,
                    **current_model_call(),
                    **fields,
                },
                ensure_ascii=False,
                default=str,
            ),
        )

    # Respond to on chat model start using serialized and messages.
    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs) -> None:
        run_key = str(run_id)
        self._started[run_key] = time.monotonic()
        self._prompt_sizes[run_key] = _prompt_sizes(messages, self.profile)
        fields: dict[str, object] = {
            "run_id": run_key,
            "batch_count": len(messages),
            "message_count": sum(len(batch) for batch in messages),
        }
        if self.settings.enabled:
            fields.update(
                prompt_log_fields(
                    messages, kwargs.get("invocation_params") or {}, self.settings
                )
            )
        self._emit(logging.INFO, "llm_start", **fields)

    # Respond to on llm end using response and run_id.
    def on_llm_end(self, response, *, run_id, **kwargs) -> None:
        run_key = str(run_id)
        started = self._started.pop(run_key, None)
        prompt_sizes = self._prompt_sizes.pop(run_key, None)
        fields: dict[str, object] = {
            "run_id": run_key,
            "duration_ms": (
                round((time.monotonic() - started) * 1000)
                if started is not None
                else None
            ),
        }
        llm_output = getattr(response, "llm_output", None) or {}
        usage = (
            llm_output.get("token_usage")
            or llm_output.get("usage")
            or llm_output.get("usage_metadata")
        )
        first_message = None
        try:
            first_message = response.generations[0][0].message
        except (AttributeError, IndexError, TypeError):
            pass
        if not usage and first_message is not None:
            usage = getattr(first_message, "usage_metadata", None)
        if isinstance(usage, dict) and first_message is not None:
            # LangChain's normalized usage may omit newer provider counters.
            # Preserve raw details when the adapter supplies them, without
            # counting the same completed call a second time.
            raw = getattr(first_message, "response_metadata", {}).get("token_usage")
            if isinstance(raw, dict):
                usage = {**usage, **{
                    key: raw[key] for key in ("input_tokens_details", "prompt_tokens_details")
                    if isinstance(raw.get(key), dict)
                }}
        if usage:
            fields["usage"] = usage
            if prompt_sizes is not None:
                fields["stable_prompt_bytes"], fields["dynamic_prompt_bytes"] = (
                    prompt_sizes
                )
            record_llm_usage(
                usage,
                model=self.model,
                profile=self.profile,
                prompt_sizes=prompt_sizes,
            )
        if self.settings.log_content and first_message is not None:
            fields["response"] = _redact(
                _message_text(first_message),
                self.settings.content_limit,
            )
            fields["response_message"] = redact_log_value(
                first_message, self.settings.content_limit
            )
        self._emit(logging.INFO, "llm_end", **fields)

    # Respond to on llm error using error and run_id.
    def on_llm_error(self, error, *, run_id, **kwargs) -> None:
        run_key = str(run_id)
        started = self._started.pop(run_key, None)
        self._prompt_sizes.pop(run_key, None)
        self._emit(
            logging.ERROR,
            "llm_error",
            run_id=run_key,
            duration_ms=(
                round((time.monotonic() - started) * 1000)
                if started is not None
                else None
            ),
            error_type=type(error).__name__,
            error=_redact(str(error), self.settings.content_limit)
            if self.settings.log_content
            else None,
        )
