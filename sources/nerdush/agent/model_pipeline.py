from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.agents.structured_output import StructuredOutputError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langgraph.errors import GraphBubbleUp

from nerdush.config import ConversationSegmentSettings, RetrySettings
from nerdush.observability import (
    begin_model_call,
    current_request_id,
    record_model_attempt,
)
from nerdush.observability.llm_logging import model_call_context
from nerdush.models.response_continuation import prepare_continuation_fallback
from nerdush.models.reference_context import prepare_reference_base
from nerdush.presentation.answer import scalar_fact_paths
from nerdush.tool_runtime import current_tool_state, lookup_entry, model_readable

from .budget_middleware import ModelInputBudgetExceeded, ModelInputBudgetMiddleware
from .output_sanitization import sanitize_model_response
from .progress import progress_operation
from .resilience import classify_failure, retry_async

logger = logging.getLogger(__name__)

_MODEL_CANDIDATE_KEY = "nerdush_model_candidate"
_MODEL_NAME_KEY = "nerdush_model_name"
_MODEL_CONNECTION_KEY = "nerdush_model_connection"
_LARGE_RETAINED_TOOL_PAYLOAD_CHARS = 250_000


class ModelOutputMissing(RuntimeError):
    """The provider returned no usable assistant response."""


class AnswerStructureError(ValueError):
    """Carry the completed tool transcript into bounded answer repair."""

    def __init__(self, messages, reason="structured_answer_required"):
        super().__init__(reason)
        self.messages = messages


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


def _execution_messages(messages, *, answer_name, search_limit, runtime_messages):
    """Describe executed work without choosing a query, source or final evidence."""
    messages = [m for m in messages if m.additional_kwargs.get('nerdush_context') != 'query_execution']
    rounds = sum(isinstance(m, AIMessage) and any(c.get('name') != answer_name for c in m.tool_calls)
                 for m in messages)
    state = current_tool_state()
    exhausted = search_limit is not None and rounds >= search_limit
    if state is not None:
        exhausted = exhausted or state.model_tool_calls >= state.max_model_tool_calls
    if not runtime_messages:
        return messages, exhausted
    selections = []
    if state is not None:
        for entry in state.entries.values():
            if entry.name != 'query_infrastructure' or not model_readable(entry):
                continue
            try:
                result = json.loads(entry.payload)
            except (ValueError, TypeError):
                continue
            if not isinstance(result, dict):
                continue
            selections.append({
                'evidence_id': entry.evidence_id, 'result_ref': result.get('result_ref'),
                'columns': result.get('columns', []),
                'total_rows': result.get('preview', {}).get('total_rows', result.get('total_rows')),
                'query_complete': result.get('query_complete'),
                'preview': {key: result.get('preview', {}).get(key)
                            for key in ('returned_rows', 'total_rows', 'complete')},
                'scalar_paths': scalar_fact_paths(result),
                'execution_status': result.get('execution_status'), 'availability': result.get('availability'),
                'coverage': {key: result.get('coverage', {}).get(key) for key in ('objects', 'fields', 'predicates')},
                'freshness': result.get('freshness', {}).get('status'),
                'issues': sorted({str(issue.get('code')) for issue in result.get('issues', [])}),
                'cache_replays': sum(c.cache_hit for c in state.calls if c.key == entry.key),
            })
    if selections or exhausted:
        data = {'search_rounds': rounds, 'search_round_limit': search_limit, 'search_complete': exhausted,
                'results': selections}
        text = runtime_messages['query_progress'].format(data=json.dumps(data, ensure_ascii=False))
        if exhausted:
            text += '\n' + runtime_messages['search_complete']
        messages = [*messages, SystemMessage(content=text, additional_kwargs={
            'derived_context': True, 'nerdush_context': 'query_execution'})]
    return messages, exhausted


def _fit_tool_messages(messages: list, budget: ModelInputBudgetMiddleware) -> list:
    """Move older tool payloads out of the active window without deleting evidence."""

    target = max(512, budget.settings.tool_result_reserve_tokens)
    state = current_tool_state()
    if state is None:
        return messages
    result = list(messages)
    newest_exchange = max((index for index, message in enumerate(result)
                           if isinstance(message, AIMessage) and message.tool_calls), default=-1)
    # The character estimate can undercount dense serialized JSON. A large
    # retained result that has already had a model turn must be reduced before
    # the next provider call, even if the estimate still shows spare context.
    oversized_old = any(isinstance(message, ToolMessage) and isinstance(message.content, str)
                        and len(message.content) >= _LARGE_RETAINED_TOOL_PAYLOAD_CHARS
                        for index, message in enumerate(result) if index < newest_exchange)
    if budget.remaining_tokens(result) >= target and not oversized_old:
        return messages
    for index, message in enumerate(result):
        if not isinstance(message, ToolMessage):
            continue
        oversized_old = (index < newest_exchange and isinstance(message.content, str)
                         and len(message.content) >= _LARGE_RETAINED_TOOL_PAYLOAD_CHARS)
        if budget.remaining_tokens(result) >= target and not oversized_old:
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
            if tool_name in {"search_conversation_segments", "get_conversation_segment"}:
                if index > newest_exchange:
                    # The model has not read this batch yet. Older pages may be
                    # references; the newest source must remain visible at least once.
                    continue
                # The transcript remains canonical. Retain enough navigation to
                # read the same page again or continue, with the same tool call ID.
                call = next((call for previous in reversed(result[:index])
                             if isinstance(previous, AIMessage)
                             for call in previous.tool_calls
                             if call.get("id") == message.tool_call_id), None)
                replacement = json.dumps({
                    "schema": "conversation-history-reference/v2",
                    "tool": tool_name,
                    "arguments": call.get("args", {}) if call else {},
                    **{key: decoded[key] for key in ("history_identity", "message_range",
                        "content_hash", "next_cursor", "revision") if key in decoded},
                    "preview_omitted": True,
                    "derived_context": True,
                    "message": "Source text remains in conversation history. Re-read the page for exact text; follow next_cursor to continue.",
                }, ensure_ascii=False)
                if len(replacement) < len(content):
                    result[index] = message.model_copy(update={"content": replacement})
                continue
            if tool_name == "query_infrastructure":
                from .infrastructure_delivery import retained_result_delivery
                from .paging import estimate_tokens
                entry = None
                for saved in state.entries.values():
                    if saved.name != tool_name:
                        continue
                    try:
                        original = json.loads(saved.payload)
                    except (TypeError, ValueError):
                        continue
                    if (saved.payload == content or isinstance(original, dict) and decoded.get("result_ref")
                            and original.get("result_ref") == decoded["result_ref"]):
                        entry = saved
                        break
                if entry is None and state.interface_standard is not None:
                    call = next((call for previous in reversed(result[:index]) if isinstance(previous, AIMessage)
                                 for call in previous.tool_calls if call.get("id") == message.tool_call_id), None)
                    if call is not None:
                        try:
                            entry = lookup_entry(tool_name, state.interface_standard.resolve_call(tool_name, call["args"]))
                        except (TypeError, ValueError):
                            pass
                if entry is not None:
                    desired = estimate_tokens(content, chars_per_token=state.chars_per_token) - (
                        target - budget.remaining_tokens(result))
                    if oversized_old:
                        desired = min(max(1024, desired), state.model_tool_result_target_tokens or 16384)
                    try:
                        replacement = retained_result_delivery(content, entry, state,
                                                               available_tokens=max(0, desired))
                    except ModelInputBudgetExceeded:
                        # Preserve the standard envelope; the normal final budget
                        # check reports an impossible input size explicitly.
                        continue
                    result[index] = message.model_copy(update={"content": replacement})
                    continue
                # An infrastructure envelope must never become a legacy stub.
                continue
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
                **({key: decoded[key] for key in ("result_ref", "row_count", "total_rows", "query_complete", "source") if key in decoded}
                   if isinstance(decoded, dict) else {}),
                "message": (
                    "Earlier tool content moved out of the active input window. "
                    "The complete result remains retained for presentation. "
                    "Use result_ref for full delivery; a partial preview does not establish full-scope findings. "
                    "Do not request pages merely to display them."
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
    if response.structured_response is not None:
        return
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
        answer_schema: type | None = None,
        retry_settings: RetrySettings | None = None,
        search_round_limit: int | None = None,
        runtime_messages: dict | None = None,
    ) -> None:
        super().__init__()
        if not candidates:
            raise ValueError("model call pipeline requires at least one candidate")
        self.candidates = list(candidates)
        self.budget_settings = budget_settings
        self.retry_settings = retry_settings or RetrySettings(provider_max_attempts=1)
        self.answer_schema = answer_schema
        self.search_round_limit = search_round_limit
        self.runtime_messages = runtime_messages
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
            budget = ModelInputBudgetMiddleware(
                self.budget_settings, [*request.tools, *([self.answer_schema] if self.answer_schema else [])], context_length=candidate.context_length,
                max_output_tokens=candidate.max_output_tokens)
            messages = _candidate_messages(
                request.messages,
                candidate.static_system_message,
            )
            messages, search_complete = _execution_messages(messages,
                answer_name=self.answer_schema.__name__ if self.answer_schema is not None else '',
                search_limit=self.search_round_limit, runtime_messages=self.runtime_messages)
            messages = _fit_tool_messages(
                messages, budget
            )
            # Budget failures are policy failures. They do not trigger a blind
            # switch to a model with an unrelated context window.
            budget.check_messages(messages)
            tool_state = current_tool_state()
            remaining = budget.remaining_tokens(messages)
            if tool_state is not None:
                tool_state.model_input_available_tokens = max(0, remaining
                    - budget.settings.per_message_overhead_tokens - self.budget_settings.tool_result_reserve_tokens)
                tool_state.model_tool_result_target_tokens = self.budget_settings.max_model_tool_result_tokens
                tool_state.model_input_used_tool_tokens = 0
            final_only = search_complete or remaining < self.budget_settings.tool_result_reserve_tokens
            if final_only and self.answer_schema is None:
                raise ModelInputBudgetExceeded("no reserved input space remains for another tool exchange")
            candidate_request = request.override(
                model=candidate.model,
                messages=messages,
                **({"tools": []} if final_only else {}),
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
                        "effective_context_length": budget.context_length,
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
                call_candidate: ModelCallCandidate = candidate,
                continuation_fallback_used: bool = False,
            ) -> ModelResponse:
                nonlocal provider_attempt
                provider_attempt += 1
                with (
                    model_call_context(model_call_index=model_call_index,
                                       candidate_index=index, provider_attempt=provider_attempt),
                    progress_operation("model_call", model=call_candidate.api_model_name or call_candidate.model_name,
                                       connection=call_candidate.connection_name, call=model_call_index,
                                       attempt=provider_attempt) as measured,
                ):
                    try:
                        await prepare_reference_base(call_candidate.model)
                        response = sanitize_model_response(await handler(bound_request))
                    except StructuredOutputError as exc:
                        raw = getattr(exc, "ai_message", None)
                        rejected = AIMessage(content=json.dumps({"rejected_answer":
                            raw.tool_calls if raw is not None and raw.tool_calls else getattr(raw, "content", "")},
                            ensure_ascii=False))
                        raise AnswerStructureError([*bound_request.messages, rejected],
                                                   "invalid_structured_answer") from exc
                    except Exception as exc:
                        if not continuation_fallback_used and prepare_continuation_fallback(exc):
                            # One protocol-specific full replay precedes normal
                            # provider fallback. It gets its own run/attempt and
                            # never replays the deterministic tools themselves.
                            return await invoke_candidate(bound_request, call_candidate, True)
                        raise
                    _ensure_response_present(response)
                    message = _response_ai_message(response)
                    if response.structured_response is not None and message is not None and any(
                            call["name"] in {getattr(tool, "name", "") for tool in bound_request.tools}
                            for call in message.tool_calls):
                        raise AnswerStructureError([*bound_request.messages,
                                                    AIMessage(content="Final answer mixed with data acquisition.")],
                                                   "final_answer_must_follow_data_tools")
                    if (bound_request.response_format is not None and response.structured_response is None
                            and message is not None and not message.tool_calls):
                        raise AnswerStructureError([*bound_request.messages, *response.result])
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
