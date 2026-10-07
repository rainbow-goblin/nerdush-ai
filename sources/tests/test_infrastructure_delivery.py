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
