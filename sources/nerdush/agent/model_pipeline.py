from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langgraph.errors import GraphBubbleUp

from nerdush.config import ConversationSegmentSettings, RetrySettings
from nerdush.observability import (
    begin_model_call,
    current_request_id,
    record_model_attempt,
)
from nerdush.tool_runtime import current_tool_state

from .budget_middleware import ModelInputBudgetExceeded, ModelInputBudgetMiddleware
from .output_sanitization import sanitize_model_response
from .progress import progress_operation
from .resilience import classify_failure, retry_async

logger = logging.getLogger(__name__)

_MODEL_CANDIDATE_KEY = "nerdush_model_candidate"
_MODEL_NAME_KEY = "nerdush_model_name"
_MODEL_CONNECTION_KEY = "nerdush_model_connection"


class ModelOutputMissing(RuntimeError):
    """The provider returned no usable assistant response."""


@dataclass(frozen=True, slots=True)
class ModelCallCandidate:
    label: str
    model_name: str
    connection_name: str
    model: BaseChatModel
    static_system_message: SystemMessage
    context_length: int
    max_output_tokens: int
    api_model_name: str = ""


def selected_model_candidate(messages: list) -> tuple[str, str, str] | None:
    """Return the candidate stamped on the latest model response."""

    for message in reversed(messages):
        if not isinstance(message, AIMessage):
            continue
        metadata = message.additional_kwargs
        label = str(metadata.get(_MODEL_CANDIDATE_KEY, ""))
        if label:
            return (
                label,
                str(metadata.get(_MODEL_NAME_KEY, "")),
                str(metadata.get(_MODEL_CONNECTION_KEY, "")),
            )
    return None


def _candidate_messages(
    messages: list,
    static_system_message: SystemMessage,
) -> list:
    """Rebuild the provider-specific static prefix and retain tool-loop state."""

    rebuilt = list(messages)
    if rebuilt and isinstance(rebuilt[0], SystemMessage):
        rebuilt[0] = static_system_message
    else:
        rebuilt.insert(0, static_system_message)
    return rebuilt


def _fit_tool_messages(messages: list, budget: ModelInputBudgetMiddleware) -> list:
    """Move older tool payloads out of the active window without deleting evidence."""

    target = max(512, budget.settings.tool_result_reserve_tokens)
    if budget.remaining_tokens(messages) >= target:
        return messages
    state = current_tool_state()
    if state is None:
        return messages
    result = list(messages)
    for index, message in enumerate(result):
        if budget.remaining_tokens(result) >= target:
            break
        if not isinstance(message, ToolMessage):
            continue
        tool_name = message.name or next(
            (
                str(call.get("name", ""))
                for previous in reversed(result[:index])
                if isinstance(previous, AIMessage)
                for call in (previous.tool_calls or [])
                if str(call.get("id", "")) == message.tool_call_id
            ),
            "",
        )
        if tool_name == "consult_model":
            continue
        content = message.content
        if not isinstance(content, str) or len(content) < 1024:
            continue
        refs: list[str] = []
        try:
            decoded = json.loads(content)
        except (TypeError, ValueError):
            decoded = None
        if isinstance(decoded, dict):
            if decoded.get("evidence_ref"):
                refs.append(str(decoded["evidence_ref"]))
            loaded = decoded.get("loaded", [])
            refs.extend(
                str(item["evidence_ref"])
                for item in (loaded if isinstance(loaded, list) else [])
                if isinstance(item, dict) and item.get("evidence_ref")
            )
        refs.extend(
            entry.evidence_ref
            for entry in state.entries.values()
            if entry.name == tool_name and entry.payload == content
        )
        if not refs:
            continue
        replacement = json.dumps(
            {
                "format": "evidence-window-reference-v1",
                "evidence_refs": list(dict.fromkeys(refs)),
                "message": (
                    "Earlier tool content moved out of the active input window. "
                    "The complete result remains in the request evidence registry; "
                    + ("use query_topology2 with operation=read_result, evidence_refs and start_part "
                       "for any details needed again." if tool_name == "query_topology2" else
                       "use read_evidence_parts for any details needed again.")
                ),
            },
            ensure_ascii=False,
        )
        result[index] = message.model_copy(update={"content": replacement})
    return result


# Produce response ai message for the agent's evidence workflow.
def _response_ai_message(response: ModelResponse) -> AIMessage | None:
    return next(
        (
            message
            for message in reversed(response.result)
            if isinstance(message, AIMessage)
        ),
        None,
    )


# Ensure response present.
def _ensure_response_present(response: ModelResponse) -> None:
    message = _response_ai_message(response)
    if message is None:
        raise ModelOutputMissing("model call returned no assistant message")
    if message.tool_calls:
        return
    answer = str(message.text).strip()
    if not answer:
        raise ModelOutputMissing("model returned no final assistant text")


# Produce stamp response for the agent's evidence workflow.
def _stamp_response(
    response: ModelResponse,
    candidate: ModelCallCandidate,
) -> ModelResponse:
    stamped = []
    for message in response.result:
        if not isinstance(message, AIMessage):
            stamped.append(message)
            continue
        metadata = {
            **message.additional_kwargs,
            _MODEL_CANDIDATE_KEY: candidate.label,
            _MODEL_NAME_KEY: candidate.model_name,
            _MODEL_CONNECTION_KEY: candidate.connection_name,
        }
        stamped.append(message.model_copy(update={"additional_kwargs": metadata}))
    return ModelResponse(
        result=stamped,
        structured_response=response.structured_response,
    )


def _retryable_model_failure(exc: Exception) -> bool:
    """Separate provider/output failures from policy and programming defects."""

    if isinstance(exc, ModelOutputMissing):
        return True
    if isinstance(exc, ModelInputBudgetExceeded):
        return False
    if isinstance(exc, (AssertionError, TypeError, ValueError)):
        return False
    return classify_failure(exc, component="provider").retryable


def _retry_same_provider(exc: BaseException) -> bool:
    """Retry transport/provider availability only, never output/policy guards."""

    if isinstance(exc, (ModelOutputMissing, ModelInputBudgetExceeded)):
        return False
    return classify_failure(exc, component="provider").retryable


class ModelCallPipelineMiddleware(AgentMiddleware):
    """Run ordered model fallback inside one accumulated agent/tool loop."""

    # Initialize ModelCallPipelineMiddleware from the supplied settings and
    # collaborators.
    def __init__(
        self,
        candidates: list[ModelCallCandidate],
        *,
        budget_settings: ConversationSegmentSettings,
        tools: list,
        retry_settings: RetrySettings | None = None,
    ) -> None:
        super().__init__()
        if not candidates:
            raise ValueError("model call pipeline requires at least one candidate")
        self.candidates = list(candidates)
        self.budget_settings = budget_settings
        self.retry_settings = retry_settings or RetrySettings(provider_max_attempts=1)
        self._budgets = {
            candidate.label: ModelInputBudgetMiddleware(
                budget_settings,
                tools,
                context_length=candidate.context_length,
                max_output_tokens=candidate.max_output_tokens,
            )
            for candidate in candidates
        }

    # Produce awrap model call for the agent's evidence workflow.
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        last_exception: Exception | None = None
        model_call_index = begin_model_call()
        for index, candidate in enumerate(self.candidates):
            if index:
                with progress_operation("model_fallback", model=candidate.api_model_name or candidate.model_name,
                                        connection=candidate.connection_name,
                                        call=model_call_index,
                                        reason=classify_failure(last_exception, component="provider").code):
                    pass
            messages = _candidate_messages(
                request.messages,
                candidate.static_system_message,
            )
            messages = _fit_tool_messages(
                messages, self._budgets[candidate.label]
            )
            # Budget failures are policy failures. They do not trigger a blind
            # switch to a model with an unrelated context window.
            self._budgets[candidate.label].check_messages(messages)
            tool_state = current_tool_state()
            if tool_state is not None:
                tool_state.model_input_available_tokens = min(
                    self.budget_settings.max_model_tool_result_tokens,
                    max(0, self._budgets[candidate.label].remaining_tokens(messages) - 256),
                )
            candidate_request = request.override(
                model=candidate.model,
                messages=messages,
            )
            logger.info(
                "MODEL_SELECTED %s",
                json.dumps(
                    {
                        "request_id": current_request_id(),
                        "model": candidate.model_name,
                        "connection": candidate.connection_name,
                        "candidate_index": index,
                        "context_length": candidate.context_length,
                        "effective_context_length": self._budgets[candidate.label].context_length,
                        "max_model_tool_result_tokens": self.budget_settings.max_model_tool_result_tokens,
                        "max_output_tokens": candidate.max_output_tokens,
                    },
                    sort_keys=True,
                ),
            )
            provider_attempt = 0
            # Invoke candidate.
            async def invoke_candidate(
                bound_request: ModelRequest = candidate_request,
            ) -> ModelResponse:
                nonlocal provider_attempt
                provider_attempt += 1
                with progress_operation("model_call", model=candidate.api_model_name or candidate.model_name,
                                        connection=candidate.connection_name, call=model_call_index,
                                        attempt=provider_attempt) as measured:
                    response = sanitize_model_response(await handler(bound_request))
                    _ensure_response_present(response)
                    message = _response_ai_message(response)
                    measured["tools"] = len(message.tool_calls) if message else 0
                    return response

            try:
                response = await retry_async(
                    invoke_candidate,
                    operation_name=f"provider.{candidate.label}",
                    component="provider",
                    max_attempts=(
                        self.retry_settings.provider_max_attempts
                        if self.retry_settings.enabled
                        else 1
                    ),
                    initial_delay_seconds=self.retry_settings.initial_delay_seconds,
                    max_delay_seconds=self.retry_settings.max_delay_seconds,
                    rate_limit_max_delay_seconds=self.retry_settings.rate_limit_max_delay_seconds,
                    retry_predicate=_retry_same_provider,
                    jitter=self.retry_settings.jitter,
                )
            except GraphBubbleUp:
                raise
            except Exception as exc:
                record_model_attempt(
                    label=candidate.label,
                    model=candidate.model_name,
                    connection=candidate.connection_name,
                    outcome="failed",
                    error_type=type(exc).__name__,
                    model_call_index=model_call_index,
                    candidate_index=index,
                )
                logger.warning(
                    "Model-call candidate failed request_id=%s candidate=%s "
                    "error_type=%s",
                    current_request_id(),
                    candidate.label,
                    type(exc).__name__,
                )
                last_exception = exc
                if not _retryable_model_failure(exc):
                    raise
                continue

            record_model_attempt(
                label=candidate.label,
                model=candidate.model_name,
                connection=candidate.connection_name,
                outcome="success",
                model_call_index=model_call_index,
                candidate_index=index,
            )
            return _stamp_response(response, candidate)

        if last_exception is not None:
            raise last_exception
        raise RuntimeError("model call pipeline exhausted without an attempt")
