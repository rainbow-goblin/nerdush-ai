from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Iterable, Sequence

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from nerdush.config import ConversationSegmentSettings


class ModelInputBudgetExceeded(RuntimeError):
    """The complete request does not fit the selected model's actual window."""


# Format the content text from content.
def content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text", "")) if isinstance(block, dict) else str(block)
            for block in content
        )
    return str(content)


# Estimate tokens.
def estimate_tokens(text: str, *, chars_per_token: float = 3.0) -> int:
    if not text:
        return 0
    return max(1, math.ceil(len(text) / chars_per_token))


# Produce messages tokens for this module's workflow.
def messages_tokens(
    messages: Iterable[BaseMessage],
    *,
    chars_per_token: float,
    per_message_overhead_tokens: int,
) -> int:
    total = 0
    for message in messages:
        payload = content_text(message.content)
        if isinstance(message, AIMessage) and message.tool_calls:
            payload += json.dumps(message.tool_calls, ensure_ascii=False, default=str)
        total += estimate_tokens(payload, chars_per_token=chars_per_token)
        total += per_message_overhead_tokens
        # A saved reference response can add its acknowledgement/reasoning to
        # provider context even though the full reference remains local here.
        image_tokens = message.additional_kwargs.get("nerdush_image_tokens", 0)
        if type(image_tokens) is int and image_tokens > 0:
            total += image_tokens
        overhead = message.additional_kwargs.get("nerdush_reference_overhead_tokens", 0)
        if type(overhead) is int and overhead > 0:
            total += overhead
    return total


# Produce tool schema tokens for this module's workflow.
def tool_schema_tokens(
    tools: Iterable[object], *, chars_per_token: float
) -> int:
    contracts: list[dict[str, object]] = []
    for item in tools:
        # Count the public contract sent to the model, not BaseTool.args_schema.
        # args_schema includes injected parameters such as ToolRuntime; its
        # Callable fields are intentionally not JSON-schema compatible and are
        # never visible to the model. LangChain's provider conversion filters
        # those injected arguments in the same way as bind_tools/create_agent.
        contracts.append(convert_to_openai_tool(item))
    if not contracts:
        return 0
    return estimate_tokens(
        json.dumps(contracts, ensure_ascii=False, sort_keys=True, default=str),
        chars_per_token=chars_per_token,
    )


@dataclass(frozen=True, slots=True)
class InputBudget:
    model_context_length: int
    system_prompt_tokens: int
    tool_schema_tokens: int
    max_output_tokens: int
    tool_result_reserve_tokens: int
    safety_margin_tokens: int
    reference_overhead_tokens: int = 0

    # Produce effective input budget for this module's workflow.
    @property
    def effective_input_budget(self) -> int:
        return max(
            1,
            self.model_context_length
            - self.system_prompt_tokens
            - self.tool_schema_tokens
            - self.max_output_tokens
            - self.tool_result_reserve_tokens
            - self.safety_margin_tokens
            - self.reference_overhead_tokens,
        )


# Calculate input budget.
def calculate_input_budget(
    settings: ConversationSegmentSettings,
    *,
    system_prompt: str,
    tools: Iterable[object],
    model_context_length: int | None = None,
    max_output_tokens: int | None = None,
    reference_overhead_tokens: int = 0,
) -> InputBudget:
    return InputBudget(
        model_context_length=model_context_length or settings.context_length,
        system_prompt_tokens=estimate_tokens(
            system_prompt, chars_per_token=settings.chars_per_token
        ),
        tool_schema_tokens=tool_schema_tokens(
            tools, chars_per_token=settings.chars_per_token
        ),
        max_output_tokens=max_output_tokens or settings.max_output_tokens,
        tool_result_reserve_tokens=settings.tool_result_reserve_tokens,
        safety_margin_tokens=settings.safety_margin_tokens,
        reference_overhead_tokens=reference_overhead_tokens,
    )


# Check prompt fits for this module's workflow.
def prompt_fits(
    messages: Iterable[BaseMessage],
    extra_text: Iterable[str],
    *,
    budget: InputBudget,
    settings: ConversationSegmentSettings,
) -> bool:
    used = messages_tokens(
        messages,
        chars_per_token=settings.chars_per_token,
        per_message_overhead_tokens=settings.per_message_overhead_tokens,
    ) + sum(
        estimate_tokens(value, chars_per_token=settings.chars_per_token)
        for value in extra_text
    )
    return used <= budget.effective_input_budget


def complete_turn_overlap(
    messages: Sequence[BaseMessage], turns: int
) -> list[BaseMessage]:
    """Return the last completed turns without cutting a tool exchange.

    A turn starts at a human message. An AI tool-call message and its ToolMessages
    remain attached to the final assistant response. Incomplete trailing tool
    exchanges are retained in full even when they exceed the requested overlap.
    """

    if not messages:
        return []
    human_indexes = [
        index for index, message in enumerate(messages) if message.type == "human"
    ]
    if not human_indexes:
        return list(messages) if _has_unfinished_tool_exchange(messages) else []
    start = human_indexes[max(0, len(human_indexes) - turns)]
    overlap = list(messages[start:])
    if _has_unfinished_tool_exchange(messages[:start]):
        tool_start = _unfinished_tool_start(messages[:start])
        if tool_start is not None:
            overlap = list(messages[tool_start:])
    return overlap


# Check whether the value has unfinished tool exchange.
def _has_unfinished_tool_exchange(messages: Sequence[BaseMessage]) -> bool:
    return _unfinished_tool_start(messages) is not None


# Produce unfinished tool start for this module's workflow.
def _unfinished_tool_start(messages: Sequence[BaseMessage]) -> int | None:
    pending: set[str] = set()
    start: int | None = None
    for index, message in enumerate(messages):
        if isinstance(message, AIMessage) and message.tool_calls:
            if not pending:
                start = index
            pending.update(str(call.get("id", "")) for call in message.tool_calls)
        elif isinstance(message, ToolMessage):
            pending.discard(str(message.tool_call_id))
            if not pending:
                start = None
    return start if pending else None


def input_budget_utilization(
    messages: Iterable[BaseMessage],
    extra_text: Iterable[str],
    *,
    budget: InputBudget,
    settings: ConversationSegmentSettings,
) -> float:
    """Fraction of the effective input budget currently in use.

    Report model-window pressure independently of the soft source-segment
    and hot-history targets. It does not schedule or block archive work.
    """
    used = messages_tokens(
        messages,
        chars_per_token=settings.chars_per_token,
        per_message_overhead_tokens=settings.per_message_overhead_tokens,
    ) + sum(
        estimate_tokens(value, chars_per_token=settings.chars_per_token)
        for value in extra_text
    )
    return used / budget.effective_input_budget
