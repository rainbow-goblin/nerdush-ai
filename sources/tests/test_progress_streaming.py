import asyncio
import time

from nerdush.agent import progress
from nerdush.agent.service import AgentService
from nerdush.agent.progress import (
    PROGRESS_SCHEMA,
    ProgressEvent,
    emit_graph_progress,
    progress_phase_for_node,
    split_stream_part,
)


def test_progress_event_round_trip_is_bounded_and_content_free() -> None:
    event = ProgressEvent.create(
        request_id="request-1",
        phase="collecting_evidence",
        node="collect_evidence",
        detail="x" * 500,
    )

    restored = ProgressEvent.from_payload(event.as_dict())

    assert restored is not None
    assert restored.request_id == "request-1"
    assert restored.phase == "collecting_evidence"
    assert restored.status == "started"
    assert restored.node == "collect_evidence"
    assert len(restored.detail) == 128
    assert set(event.as_dict()) == {
        "schema",
        "request_id",
        "phase",
        "status",
        "emitted_at",
        "node",
        "detail",
    }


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


def test_graph_progress_uses_custom_stream_writer(monkeypatch) -> None:
    emitted = []
    monkeypatch.setattr(progress, "get_stream_writer", lambda: emitted.append)
    event = ProgressEvent.create(request_id="request-1", phase="validating")

    emit_graph_progress(event)

    assert emitted == [event.as_dict()]


def test_stream_parser_supports_langgraph_v1_and_v2_shapes() -> None:
    assert split_stream_part(("custom", {"value": 1})) == (
        "custom",
        {"value": 1},
    )
    assert split_stream_part({"type": "updates", "data": {"node": {}}}) == (
        "updates",
        {"node": {}},
    )


def test_every_executed_outer_node_has_a_safe_phase() -> None:
    expected = {
        "load_context": "loading_context",
        "route_request": "routing",
        "resolve_target": "resolving_target",
        "collect_evidence": "collecting_evidence",
        "delegate": "delegating",
        "respond": "generating_response",
        "validate_result": "validating",
        "persist": "persisting",
    }
    assert {name: progress_phase_for_node(name) for name in expected} == expected


def test_agent_drains_updates_and_custom_progress_without_streaming_tokens() -> None:
    class FakeGraph:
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
