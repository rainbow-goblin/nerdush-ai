from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from nerdush.config import ConversationSegmentSettings, SessionPassportSettings
from nerdush.context_budget import (
    calculate_input_budget,
    complete_turn_overlap,
    estimate_tokens,
    fit_fifo_catalog,
    prompt_fits,
    tool_schema_tokens,
)
from nerdush.agent.segment_tools import build_conversation_segment_tools
from nerdush.agent.budget_middleware import (
    ModelInputBudgetExceeded,
    ModelInputBudgetMiddleware,
)


# Regression case: effective budget reserves all non input components.
def test_effective_budget_reserves_all_non_input_components() -> None:
    settings = ConversationSegmentSettings(
        context_length=10_000,
        max_output_tokens=1000,
        tool_result_reserve_tokens=500,
        safety_margin_tokens=250,
        chars_per_token=1,
        session_passport=SessionPassportSettings(max_input_tokens=1000),
    )
    budget = calculate_input_budget(
        settings, system_prompt="x" * 100, tools=[]
    )
    assert budget.effective_input_budget == 8150


# Regression case: tool schema budget excludes injected tool runtime.
def test_tool_schema_budget_excludes_injected_tool_runtime() -> None:
    tools = build_conversation_segment_tools(object())

    assert tool_schema_tokens(tools, chars_per_token=3.0) > 0


# Regression case: fifo catalog never exceeds token budget.
def test_fifo_catalog_never_exceeds_token_budget() -> None:
    values = ["a" * 9, "b" * 9, "c" * 9]
    selected = fit_fifo_catalog(values, max_tokens=18, chars_per_token=1)
    assert selected == values[-2:]
    assert sum(estimate_tokens(item, chars_per_token=1) for item in selected) == 18


# Regression case: overlap keeps ai tool call and tool message together.
def test_overlap_keeps_ai_tool_call_and_tool_message_together() -> None:
    messages = [
        HumanMessage(content="first"),
        AIMessage(content="done"),
        HumanMessage(content="second"),
        AIMessage(
            content="",
            tool_calls=[{"id": "call-1", "name": "lookup", "args": {}}],
        ),
        ToolMessage(content="result", tool_call_id="call-1"),
        AIMessage(content="final"),
    ]
    overlap = complete_turn_overlap(messages, 1)
    assert overlap == messages[2:]


# Regression case: current user is never admitted past effective budget.
def test_current_user_is_never_admitted_past_effective_budget() -> None:
    settings = ConversationSegmentSettings(
        context_length=2048,
        max_output_tokens=256,
        tool_result_reserve_tokens=0,
        safety_margin_tokens=0,
        chars_per_token=1,
        per_message_overhead_tokens=0,
        session_passport=SessionPassportSettings(max_input_tokens=1000),
    )
    budget = calculate_input_budget(settings, system_prompt="", tools=[])
    assert not prompt_fits(
        [HumanMessage(content="x" * 2000)],
        [],
        budget=budget,
        settings=settings,
    )


# Regression case: before model guard checks each tool loop model call.
def test_before_model_guard_checks_each_tool_loop_model_call() -> None:
    settings = ConversationSegmentSettings(
        context_length=2048,
        max_output_tokens=256,
        tool_result_reserve_tokens=0,
        safety_margin_tokens=0,
        chars_per_token=1,
        per_message_overhead_tokens=0,
        session_passport=SessionPassportSettings(max_input_tokens=1000),
    )
    middleware = ModelInputBudgetMiddleware(settings, [])
    try:
        middleware.before_model(
            {"messages": [ToolMessage(content="x" * 2000, tool_call_id="c")]},
            None,
        )
    except ModelInputBudgetExceeded:
        pass
    else:
        raise AssertionError("oversized tool result was admitted to a model call")
