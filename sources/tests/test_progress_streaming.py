import asyncio
import time
from types import SimpleNamespace

from langgraph.graph import END, START, StateGraph

from nerdush.agent import progress
from nerdush.agent import tool_execution as agent_tool_execution
from nerdush.agent import tools as agent_tools
from nerdush.agent.progress import (
    PROGRESS_SCHEMA,
    ProgressEvent,
    emit_graph_progress,
    progress_callback_scope,
    progress_phase_for_node,
    split_stream_part,
)
from nerdush.agent.service import AgentService
from nerdush.config import AgentSettings, ToolLoggingSettings
from nerdush.tool_runtime import tool_request_scope


# Regression case: progress event round trip is bounded and content free.
def test_progress_event_round_trip_is_bounded_and_content_free() -> None:
    event = ProgressEvent.create(
        request_id="request-1",
        phase="collecting_evidence",
        node="collect_evidence",
        detail="x" * 500,
        current=2,
        total=4,
    )

    restored = ProgressEvent.from_payload(event.as_dict())

    assert restored is not None
    assert restored.request_id == "request-1"
    assert restored.phase == "collecting_evidence"
    assert restored.status == "started"
    assert restored.node == "collect_evidence"
    assert len(restored.detail) == 128
    assert restored.current == 2
    assert restored.total == 4
    assert set(event.as_dict()) == {
        "schema",
        "request_id",
        "phase",
        "status",
        "emitted_at",
        "node",
        "detail",
        "current",
        "total",
    }


# Regression case: progress event rejects unknown or invalid payloads.
def test_progress_event_rejects_unknown_or_invalid_payloads() -> None:
    assert ProgressEvent.from_payload({"schema": "other"}) is None
    assert (
        ProgressEvent.from_payload(
            {
                "schema": PROGRESS_SCHEMA,
                "request_id": "request-1",
                "phase": "internal_reasoning",
                "status": "started",
                "emitted_at": time.time(),
            }
        )
        is None
    )

    invalid_counter = ProgressEvent.create(
        request_id="request-1",
        phase="collecting_evidence",
    ).as_dict()
    invalid_counter["current"] = 5
    invalid_counter["total"] = 4
    assert ProgressEvent.from_payload(invalid_counter) is None


# Regression case: graph progress uses custom stream writer.
def test_graph_progress_uses_custom_stream_writer(monkeypatch) -> None:
    emitted = []
    monkeypatch.setattr(progress, "get_stream_writer", lambda: emitted.append)
    event = ProgressEvent.create(request_id="request-1", phase="validating")

    emit_graph_progress(event)

    assert emitted == [event.as_dict()]


# Regression case: progress callback scope bridges nested runtime.
def test_progress_callback_scope_bridges_nested_runtime(monkeypatch) -> None:
    emitted = []
    writer_calls = []
    monkeypatch.setattr(progress, "get_stream_writer", lambda: writer_calls.append)
    event = ProgressEvent.create(request_id="request-1", phase="delegating")

    with progress_callback_scope(emitted.append):
        emit_graph_progress(event)

    assert emitted == [event]
    assert writer_calls == []


# Regression case: stream parser supports langgraph v1 and v2 shapes.
def test_stream_parser_supports_langgraph_v1_and_v2_shapes() -> None:
    assert split_stream_part(("custom", {"value": 1})) == (
        "custom",
        {"value": 1},
    )
    assert split_stream_part({"type": "updates", "data": {"node": {}}}) == (
        "updates",
        {"node": {}},
    )


# Regression case: every executed outer node has a safe phase.
def test_every_executed_outer_node_has_a_safe_phase() -> None:
    # A hand-typed subset of node names goes stale exactly the way this
    # dict itself did: five nodes were added to the graph across three
    # releases and none of them ever showed up here, because nothing forced
    # this list to track the graph. Build a real (I/O-free) AgentService and
    # ask its compiled graph for the actual node names instead.
    class _Models:
        # Initialize _Models from the supplied settings and collaborators.
        def __init__(self) -> None:
            self.defaults = SimpleNamespace(
                system_prompt="STATIC", options={}, temperature=None, mode="tool_agent"
            )

    service = AgentService(
        settings=AgentSettings(),
        models=_Models(),
        sessions=SimpleNamespace(),
        tools=[],
    )
    node_names = {
        name for name in service.graph.get_graph().nodes if not name.startswith("__")
    }
    assert node_names  # the graph must have real nodes for this check to mean anything

    missing = {name for name in node_names if progress_phase_for_node(name) is None}
    assert not missing, (
        f"nodes with no progress phase, so no signal reaches the user while they "
        f"run: {sorted(missing)}"
    )


# Regression case: agent drains updates and custom progress without streaming tokens.
def test_agent_drains_updates_and_custom_progress_without_streaming_tokens() -> None:
    class FakeGraph:
        # Set up the test scenario for astream.
        async def astream(self, inputs, *, config, stream_mode):
            assert config == {"configurable": {"thread_id": "thread-1"}}
            assert stream_mode == ["updates", "custom"]
            yield (
                "custom",
                ProgressEvent.create(
                    request_id=str(inputs["request_id"]),
                    phase="loading_context",
                ).as_dict(),
            )
            yield "updates", {"respond": {"answer": "final answer"}}
            yield "updates", {"persist": {}}

    service = AgentService.__new__(AgentService)
    service.graph = FakeGraph()
    events = []

    result = asyncio.run(
        service._invoke_graph_with_progress(
            {
                "request_id": "request-1",
                "thread_id": "thread-1",
                "user_text": "hello",
                "user_received_at": time.time(),
            },
            config={"configurable": {"thread_id": "thread-1"}},
            callback=events.append,
        )
    )

    assert result == {"answer": "final answer"}
    assert [event.phase for event in events] == ["loading_context"]


# Regression case: inner tool runtime publishes evidence and resume phases.
def test_inner_tool_runtime_publishes_evidence_and_resume_phases(monkeypatch) -> None:
    emitted: list[ProgressEvent] = []
    monkeypatch.setattr(agent_tool_execution, "emit_graph_progress", emitted.append)

    # Set up the test scenario for operation.
    async def operation() -> object:
        return {"status": "ok"}

    with tool_request_scope("request-1"):
        result = asyncio.run(
            agent_tools._execute_tool(
                "get_host_context",
                {"host": "node2"},
                operation,
                ToolLoggingSettings(enabled=False),
                "compact",
            )
        )

    assert result
    assert [(event.phase, event.status) for event in emitted] == [
        ("collecting_evidence", "started"),
        ("collecting_evidence", "completed"),
        ("generating_response", "started"),
    ]
    assert emitted[0].current == 1
    assert all("node2" not in event.detail for event in emitted)


# Regression case: inner delegation progress exposes only allowlisted level.
def test_inner_delegation_progress_exposes_only_allowlisted_level(monkeypatch) -> None:
    emitted: list[ProgressEvent] = []
    monkeypatch.setattr(agent_tool_execution, "emit_graph_progress", emitted.append)

    # Set up the test scenario for operation.
    async def operation() -> object:
        return {"delegated_final": True, "answer": "ok"}

    with tool_request_scope("request-1"):
        asyncio.run(
            agent_tools._execute_tool(
                "consult_model",
                {"level": "E3", "task": "secret task"},
                operation,
                ToolLoggingSettings(enabled=False),
                "compact",
                cache_enabled=False,
            )
        )

    assert emitted[0].phase == "delegating"
    assert emitted[0].detail == "E3"
    assert all("secret" not in event.detail for event in emitted)


# Regression case: nested agent tool progress reaches outer consumer.
def test_nested_agent_tool_progress_reaches_outer_consumer() -> None:
    # Set up the test scenario for operation.
    async def operation() -> object:
        return {"status": "ok"}

    # Set up the test scenario for inner tool node.
    async def inner_tool_node(state: dict) -> dict:
        await agent_tools._execute_tool(
            "get_problem_services",
            {"host": "node2"},
            operation,
            ToolLoggingSettings(enabled=False),
            "compact",
        )
        return {"tool_complete": True}

    inner_builder = StateGraph(dict)
    inner_builder.add_node("tool", inner_tool_node)
    inner_builder.add_edge(START, "tool")
    inner_builder.add_edge("tool", END)
    inner_graph = inner_builder.compile()

    # Set up the test scenario for outer respond node.
    async def outer_respond_node(state: dict) -> dict:
        await inner_graph.ainvoke(state)
        return {"answer": "final answer"}

    outer_builder = StateGraph(dict)
    outer_builder.add_node("respond", outer_respond_node)
    outer_builder.add_edge(START, "respond")
    outer_builder.add_edge("respond", END)

    service = AgentService.__new__(AgentService)
    service.graph = outer_builder.compile()
    events: list[ProgressEvent] = []
    with tool_request_scope("request-1"):
        result = asyncio.run(
            service._invoke_graph_with_progress(
                {
                    "request_id": "request-1",
                    "thread_id": "thread-1",
                    "user_text": "check node2",
                    "user_received_at": time.time(),
                },
                config={"configurable": {"thread_id": "thread-1"}},
                callback=events.append,
            )
        )

    assert result == {"answer": "final answer"}
    assert [(event.phase, event.status) for event in events] == [
        ("collecting_evidence", "started"),
        ("collecting_evidence", "completed"),
        ("generating_response", "started"),
    ]
