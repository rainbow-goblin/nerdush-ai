"""The infrastructure tool keeps one result standard across runtime boundaries."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nerdush.agent.infrastructure_tool import register_infrastructure_tool
from nerdush.agent.paging import estimate_tokens
from nerdush.agent.tool_execution import _model_delivery
from nerdush.config import ToolLoggingSettings, load_settings
from nerdush.tool_runtime import remember_entry, tool_request_scope


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "123456:test-token")
    return load_settings(Path(__file__).parents[1] / "config.yml").agent


@pytest.mark.parametrize("large_metadata", [False, True])
def test_oversized_result_retains_standard_metadata_without_missing_tools(settings, large_metadata):
    """Delivery limits reduce a preview, preserving source/execution assessments."""
    count = 200 if large_metadata else 1
    groups = {f"origin-{index}": {
        "evidence_id": f"origin-{index}", "source": "ssh", "source_observed_at": "2026-10-01T12:00:00+00:00",
        "acquisition": "cache", "availability": "present", "reason": "x" * 4000 if large_metadata else None,
    } for index in range(count)}
    result = settings.interface_standard.normalize_result({
        "result_ref": "saved-result", "rows": [{"host": f"host-{index}", "detail": "v" * 5000} for index in range(20)],
        "query_complete": True, "execution_status": "complete", "availability": "present",
        "coverage": {"objects": "complete", "fields": "complete", "predicates": "complete"},
        "freshness": {"status": "stale"},
        "observations": {"schema": "nerdush-observations/v1", "groups": groups,
                         "default_evidence_ids": list(groups)},
    })
    original = json.dumps(result, ensure_ascii=False)
    with tool_request_scope("limited", interface_standard=settings.interface_standard, chars_per_token=3) as state:
        state.model_input_available_tokens = 1024
        entry = remember_entry(name="query_infrastructure", arguments={"query": "GET hosts"},
            payload=original, payload_chars=len(original), baseline_chars=len(original), encoding="json", visible_to_model=True)
        delivered = _model_delivery(original, entry, origin="agent")
        envelope = json.loads(delivered)
        assert entry.payload == original
        assert envelope["result_ref"] == "saved-result"
        assert envelope["schema"] == result["schema"]
        assert envelope["execution_status"] == "complete"
        assert envelope["coverage"]["objects"] == "complete"
        assert envelope["freshness"]["status"] == "stale"
        assert envelope["preview"]["total_rows"] == 20 and envelope["preview"]["complete"] is False
        assert envelope["observations"]["groups"]
        for origin in envelope["observations"]["groups"].values():
            assert origin["source"] == "ssh"
            assert origin["source_observed_at"] == "2026-10-01T12:00:00+00:00"
        assert "read_evidence_parts" not in delivered and "evidence-parts-v1" not in delivered
        assert estimate_tokens(delivered, chars_per_token=3) <= state.model_input_available_tokens
        settings.interface_standard.query_result_model.model_validate(envelope)


async def test_budget_stop_uses_the_same_result_standard(settings):
    """A source that was never attempted cannot establish absence or coverage."""
    service = SimpleNamespace(query=AsyncMock(return_value={"rows": [], "query_complete": True}))
    tool = register_infrastructure_tool(service, tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="json", standard=settings.interface_standard, declaration=settings.e0_declaration)
    with tool_request_scope("budget", max_model_tool_calls=1, interface_standard=settings.interface_standard):
        await tool.ainvoke({"query": "GET hosts"})
        stopped = json.loads(await tool.ainvoke({"query": "GET services"}))
    assert service.query.await_count == 1
    assert stopped["stop_tool_calls"] is True
    assert stopped["execution_status"] == "failed"
    assert stopped["availability"] == "unknown"
    assert stopped["coverage"]["objects"] == "unknown"
    assert stopped["coverage"]["fields"] == "unknown"
    settings.interface_standard.query_result_model.model_validate(stopped)


async def test_execution_exception_preserves_original_message_in_standard(settings):
    service = SimpleNamespace(query=AsyncMock(side_effect=OSError("live socket permission denied")))
    tool = register_infrastructure_tool(service, tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="json", standard=settings.interface_standard, declaration=settings.e0_declaration)
    with tool_request_scope("failure", interface_standard=settings.interface_standard):
        failed = json.loads(await tool.ainvoke({"query": "GET hosts"}))
    assert failed["execution_status"] == "failed"
    assert failed["message"] == "live socket permission denied"
    assert failed["coverage"]["objects"] == "unknown"
    settings.interface_standard.query_result_model.model_validate(failed)


async def test_compact_configuration_keeps_infrastructure_standard_arrays(settings):
    """The shared wire structure is independent of legacy transport compression."""
    rows = [{"host": f"host-{index}", "state": "UP", "message": "same long repeated description"} for index in range(20)]
    issues = [{"source": "ssh", "message": "original gap", "code": "partial"} for _ in range(10)]
    service = SimpleNamespace(query=AsyncMock(return_value={"rows": rows, "issues": issues, "query_complete": False}))
    tool = register_infrastructure_tool(service, tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="compact", standard=settings.interface_standard, declaration=settings.e0_declaration)
    with tool_request_scope("typed-wire", interface_standard=settings.interface_standard):
        returned = json.loads(await tool.ainvoke({"query": "GET hosts"}))
    assert returned["rows"] == rows and returned["issues"] == issues
    assert isinstance(returned["diagnostics"], list)
    settings.interface_standard.query_result_model.model_validate(returned)


def test_metadata_compaction_refills_rows_and_keeps_selection_counts(settings):
    from nerdush.agent.infrastructure_delivery import retained_result_delivery
    result = settings.interface_standard.normalize_result({"result_ref": "fleet-78", "columns": ["host", "ip"],
        "rows": [{"host": f"node-{index:02d}", "ip": None} for index in range(50)], "total_rows": 78,
        "preview_complete": False, "execution_status": "complete", "availability": "present",
        "coverage": {"objects": "complete", "fields": "partial", "predicates": "complete", "missing_fields": ["ip"]},
        "freshness": {"status": "unknown"}, "observations": {"groups": {
            str(index): {"evidence_id": str(index), "source": "ssh", "reason": "large metadata " * 1000}
            for index in range(100)}, "default_evidence_ids": ["0"]}})
    original = json.dumps(result)
    with tool_request_scope("refill", interface_standard=settings.interface_standard, chars_per_token=3) as state:
        entry = remember_entry(name="query_infrastructure", arguments={}, payload=original,
                               payload_chars=len(original), baseline_chars=len(original), encoding="json", visible_to_model=True)
        delivered = json.loads(retained_result_delivery(original, entry, state, available_tokens=6000))
        assert delivered["rows"] == result["rows"]
        assert delivered["preview"]["returned_rows"] == 50 and delivered["preview"]["total_rows"] == 78
        assert delivered["preview"]["complete"] is False
        assert delivered["columns"] == ["host", "ip"]
        assert delivered["coverage"]["objects"] == "complete" and delivered["coverage"]["fields"] == "partial"
        assert delivered["freshness"]["status"] == "unknown"
        assert delivered["diagnostics"][-1]["code"] == "model_metadata_reduced"
        assert entry.payload == original


def test_impossible_envelope_budget_fails_explicitly(settings):
    from nerdush.agent.infrastructure_delivery import retained_result_delivery
    from nerdush.agent.budget_middleware import ModelInputBudgetExceeded
    result = settings.interface_standard.normalize_result({"result_ref": "saved", "rows": []})
    payload = json.dumps(result)
    with tool_request_scope("tiny", interface_standard=settings.interface_standard) as state:
        entry = remember_entry(name="query_infrastructure", arguments={}, payload=payload,
                               payload_chars=len(payload), baseline_chars=len(payload), encoding="json", visible_to_model=True)
        with pytest.raises(ModelInputBudgetExceeded, match="result contract"):
            retained_result_delivery(payload, entry, state, available_tokens=1)


@pytest.mark.parametrize("failed", [False, True])
def test_older_already_reduced_tool_message_keeps_independent_axes(settings, failed):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from nerdush.agent.infrastructure_delivery import retained_result_delivery
    from nerdush.agent.model_pipeline import _fit_tool_messages
    from nerdush.agent.budget_middleware import ModelInputBudgetMiddleware
    result = settings.interface_standard.normalize_result({"result_ref": None if failed else "older-result", "columns": ["host", "detail"],
        "rows": [] if failed else [{"host": str(index), "detail": "x" * 1000} for index in range(50)], "total_rows": 0 if failed else 78,
        "execution_status": "failed" if failed else "complete", "availability": "unknown" if failed else "present",
        "coverage": {"objects": "unknown" if failed else "complete", "fields": "partial", "predicates": "complete"},
        "freshness": {"status": "unknown"}, "observations": {"groups": {
            str(index): {"evidence_id": str(index), "source": "ssh", "reason": "x" * 5000}
            for index in range(300 if failed else 0)}, "default_evidence_ids": []}})
    payload = json.dumps(result)
    with tool_request_scope("older", interface_standard=settings.interface_standard, chars_per_token=3) as state:
        args = {"query": "MATCH (h:Host) RETURN h.name AS host"}
        entry = remember_entry(name="query_infrastructure", arguments=settings.interface_standard.resolve_call("query_infrastructure", args), payload=payload,
                               payload_chars=len(payload), baseline_chars=len(payload), encoding="json", visible_to_model=True)
        delivered = retained_result_delivery(payload, entry, state, available_tokens=3000)
        policy = settings.conversation_segments.model_copy(update={"context_length": 6000,
            "safety_margin_tokens": 0, "max_output_tokens": 256,
            "tool_result_reserve_tokens": 512, "chars_per_token": 3, "per_message_overhead_tokens": 0})
        budget = ModelInputBudgetMiddleware(policy, [])
        exchange = [AIMessage(content="", tool_calls=[{"id": "old", "name": "query_infrastructure", "args": args}]),
                    ToolMessage(content=delivered, tool_call_id="old", name="query_infrastructure")]
        filler_tokens = budget.remaining_tokens(exchange) - 412
        messages = [HumanMessage(content="x" * (filler_tokens * 3)), *exchange]
        compacted = _fit_tool_messages(messages, budget)
        assert compacted[2].content != delivered
        envelope = json.loads(compacted[2].content)
        assert envelope.get("result_ref") == result.get("result_ref") and envelope["columns"] == ["host", "detail"]
        assert envelope["execution_status"] == result["execution_status"] and envelope["availability"] == result["availability"]
        assert envelope["coverage"]["objects"] == result["coverage"]["objects"] and envelope["coverage"]["fields"] == "partial"
        assert envelope["freshness"]["status"] == "unknown" and envelope["preview"]["total_rows"] == result["preview"]["total_rows"]
        assert "evidence-window-reference" not in compacted[2].content
        assert budget.remaining_tokens(compacted) >= 512
        settings.interface_standard.query_result_model.model_validate(envelope)


def test_dense_graph_result_is_compacted_before_model_context_overflow(settings):
    """A large escaped tool payload must not pass on a prose token estimate."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from nerdush.agent.model_pipeline import _fit_tool_messages
    from nerdush.agent.budget_middleware import ModelInputBudgetMiddleware

    result = settings.interface_standard.normalize_result({
        "result_ref": "dense-result", "columns": ["host", "detail"],
        "rows": [{"host": "node1", "detail": "x" * 2_100_000}],
        "execution_status": "complete", "availability": "present",
        "coverage": {"objects": "complete", "fields": "complete", "predicates": "complete"},
    })
    payload = json.dumps(result)
    query = {"query": "GET hosts"}
    with tool_request_scope("dense-result", interface_standard=settings.interface_standard,
                            chars_per_token=1.5):
        remember_entry(name="query_infrastructure",
            arguments=settings.interface_standard.resolve_call("query_infrastructure", query),
            payload=payload, payload_chars=len(payload), baseline_chars=len(payload),
            encoding="json", visible_to_model=True)
        messages = [HumanMessage(content="s" * 420_000),
            AIMessage(content="", tool_calls=[{"id": "dense", "name": "query_infrastructure", "args": query}]),
            ToolMessage(content=payload, tool_call_id="dense", name="query_infrastructure")]
        policy = settings.conversation_segments.model_copy(update={
            "context_length": 1_000_000, "max_output_tokens": 4096,
            "tool_result_reserve_tokens": 4096, "safety_margin_tokens": 2048,
            "chars_per_token": 1.5, "per_message_overhead_tokens": 8})
        budget = ModelInputBudgetMiddleware(policy, [])
        assert ModelInputBudgetMiddleware(policy.model_copy(update={"chars_per_token": 3}), []).remaining_tokens(messages) > 4096
        assert budget.remaining_tokens(messages) < 4096
        compacted = _fit_tool_messages(messages, budget)
        assert budget.remaining_tokens(compacted) >= 4096
        envelope = json.loads(compacted[-1].content)
        assert envelope["result_ref"] == "dense-result"
        assert envelope["execution_status"] == "complete"
        assert envelope["coverage"]["objects"] == "complete"
        settings.interface_standard.query_result_model.model_validate(envelope)


def test_large_retained_result_from_an_earlier_tool_turn_is_reduced_before_provider(settings):
    """Later tool turns must not resend a megabyte-scale result in the model history."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from nerdush.agent.model_pipeline import _fit_tool_messages
    from nerdush.agent.budget_middleware import ModelInputBudgetMiddleware

    old = json.dumps(settings.interface_standard.normalize_result({
        "result_ref": "large-previous", "columns": ["host", "detail"],
        "rows": [{"host": "node1", "detail": "x" * 1_500_000}],
        "execution_status": "complete", "availability": "present",
        "coverage": {"objects": "complete", "fields": "complete", "predicates": "complete"},
    }))
    recent = json.dumps(settings.interface_standard.normalize_result({
        "result_ref": "small-latest", "columns": ["host"],
        "rows": [{"host": "node2"}],
        "execution_status": "complete", "availability": "present",
        "coverage": {"objects": "complete", "fields": "complete", "predicates": "complete"},
    }))
    old_query, recent_query = {"query": "GET old"}, {"query": "GET recent"}
    with tool_request_scope("history-compaction", interface_standard=settings.interface_standard,
                            chars_per_token=3.0):
        entry = remember_entry(name="query_infrastructure",
            arguments=settings.interface_standard.resolve_call("query_infrastructure", old_query),
            payload=old, payload_chars=len(old), baseline_chars=len(old),
            encoding="json", visible_to_model=True)
        messages = [HumanMessage(content="Inspect both results"),
            AIMessage(content="", tool_calls=[{"id": "old", "name": "query_infrastructure", "args": old_query}]),
            ToolMessage(content=old, tool_call_id="old", name="query_infrastructure"),
            AIMessage(content="", tool_calls=[{"id": "new", "name": "query_infrastructure", "args": recent_query}]),
            ToolMessage(content=recent, tool_call_id="new", name="query_infrastructure")]
        policy = settings.conversation_segments.model_copy(update={
            "context_length": 1_000_000, "chars_per_token": 3.0, "max_output_tokens": 4096})
        budget = ModelInputBudgetMiddleware(policy, [])
        assert budget.remaining_tokens(messages) >= policy.tool_result_reserve_tokens
        compacted = _fit_tool_messages(messages, budget)
        assert compacted[-1].content == recent
        assert len(compacted[2].content) < len(old) // 10
        reduced = json.loads(compacted[2].content)
        assert reduced["result_ref"] == "large-previous"
        assert reduced["coverage"]["objects"] == "complete"
        assert entry.payload == old
        settings.interface_standard.query_result_model.model_validate(reduced)
