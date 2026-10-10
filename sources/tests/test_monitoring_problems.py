"""Prove problem reports filter at Livestatus and never hydrate a healthy fleet."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from nerdush.agent.presentation import (
    AnswerBlock,
    AnswerContent,
    AnswerDraft,
    Presentation,
    render_answer,
    render_problem_report,
)
from nerdush.agent.topology2_actions import Topology2Actions
from nerdush.agent.topology2_tool import graph_scope, register_topology2_tools
from nerdush.config import (
    PresentationSettings,
    ToolLoggingSettings,
    Topology2QuerySettings,
)
from nerdush.telegram.formatting import markdown_to_telegram_html
from nerdush.telegram.paging import PendingReply
from nerdush.tool_runtime import tool_request_scope
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.livestatus import LivestatusReader, build_reader
from nerdush.topology2.problems import read_monitoring_problems
from nerdush.topology2.query import GraphQueryService, QueryError


def report_environment():
    """Build only the socket reader; no resident graph is needed for a fleet report."""
    reader = build_reader("/unused", default_catalogue(), timeout_seconds=2)
    repository = SimpleNamespace(reader=reader, resolve_host_identity=AsyncMock(return_value={
        "status": "verified", "locators": {"checkmk_host": "alias-canonical"}}))
    requests = []

    async def request(self, lines):
        requests.append(lines)
        if lines[0] == "GET services":
            return [["monitoring-only", "Disk", 1, "used 87%", 1, 1],
                    ["other", "NTP", 2, "not synchronized", 1, 1],
                    ["other", "Agent", 3, "no data", 1, 1]]
        return [["down-host", 1, "ping failed", 1, 1]]

    return repository, requests, request


async def test_general_problem_check_includes_warn_unknown_and_monitoring_only_objects():
    repository, requests, request = report_environment()
    with patch.object(LivestatusReader, "_request", request):
        result = await read_monitoring_problems(repository)
    assert len(requests) == 2 and result["query_complete"]
    assert result["counts"] == {"services": 3, "hosts": 1}
    assert {row["state"] for row in result["rows"]} == {"WARN", "CRIT", "UNKNOWN", "DOWN"}
    for lines in requests:
        assert "Filter: state != 0" in lines
        assert not any(line.startswith("Limit:") or "state_type" in line or "acknowledged" in line for line in lines)
    repository.resolve_host_identity.assert_not_awaited()


async def test_host_argument_is_resolved_then_filtered_at_source():
    repository, requests, request = report_environment()
    with patch.object(LivestatusReader, "_request", request):
        await read_monitoring_problems(repository, host="an-alias")
    assert "Filter: host_name = alias-canonical" in requests[0]
    assert "Filter: name = alias-canonical" in requests[1]
    repository.resolve_host_identity.assert_awaited_once_with("an-alias")


async def test_filtered_tool_retains_all_rows_without_duckdb_and_is_scope_isolated():
    repository, requests, request = report_environment()
    limits = Topology2QuerySettings(page_size=1)
    service = GraphQueryService(repository, limits)
    service.query = AsyncMock(side_effect=AssertionError("No DuckDB for problem reports"))
    tools = register_topology2_tools(repository, limits=limits, service=service,
        tool_logging=ToolLoggingSettings(enabled=False), tool_result_encoding="json")
    with tool_request_scope("problem-tool"), patch.object(LivestatusReader, "_request", request):
        payload = json.loads(await tools[1].ainvoke({}))
        assert len(payload["rows"]) == 1 and payload["total_rows"] == 4
        retained = service.result(payload["result_ref"], scope=graph_scope())
        assert len(retained["rows"]) == 4
        with pytest.raises(QueryError):
            service.result(payload["result_ref"], scope="another-user")
        answer = render_answer(AnswerDraft(content=AnswerContent(),
            presentation=Presentation(result_refs=[payload["result_ref"]], purpose="diagnosis")),
            service, scope=graph_scope(), language="ru")
        assert all(row["output"] in answer for row in retained["rows"])
        assert "Проблемные сервисы: 3" in answer
        assert "last_state_change" not in answer and "kind" not in answer
    assert len(requests) == 2
    service.query.assert_not_awaited()


async def test_source_failure_preserves_good_rows_and_does_not_claim_zero():
    repository, _, _ = report_environment()

    async def run(query, **kwargs):
        if query.endswith("hosts"):
            raise RuntimeError("unavailable")
        return [{"host_name": "node", "description": "NTP", "state": 2, "plugin_output": "unsynchronized"}]

    repository.reader = SimpleNamespace(run=run)
    result = await read_monitoring_problems(repository)
    assert not result["query_complete"] and result["counts"]["hosts"] is None
    answer = render_problem_report(result, settings=PresentationSettings(), language="ru")
    assert "unsynchronized" in answer and "Проблемные хосты: не проверено" in answer
    assert answer.count("Проблемные сервисы: 1") == 1
    assert "RuntimeError" not in answer and "Проблемные хосты: 0" not in answer


async def test_disabled_source_performs_no_reads_and_does_not_report_healthy():
    repository, requests, request = report_environment()
    with patch.object(LivestatusReader, "_request", request):
        result = await read_monitoring_problems(repository, live_enabled=False)
    assert result["error"] and not result["query_complete"] and not requests


async def test_compiled_problem_action_uses_filtered_path_instead_of_sql():
    query = AsyncMock(side_effect=AssertionError("No full fleet query"))
    problems = AsyncMock(return_value={"result_ref": "report", "counts": {"services": 2, "hosts": 0},
                                      "query_complete": True})
    draft = await Topology2Actions(SimpleNamespace(), query, problems=problems).execute(
        [{"action_id": "monitoring_summary"}], language="ru")
    query.assert_not_awaited()
    problems.assert_awaited_once()
    assert draft.presentation.result_refs == ["report"]


def test_mixed_explanation_steps_and_literal_code_survive_telegram_transport():
    code = 'print("```literal```")\n```\n| raw | data |\n|---|---|\n'
    draft = AnswerDraft(content=AnswerContent(blocks=[AnswerBlock(text="Explanation."),
        AnswerBlock(kind="steps", items=["Inspect the data.", "Apply the fix."]),
        AnswerBlock(kind="code", language="python", text=code)]))
    answer = render_answer(draft, None, scope="none")
    reply = PendingReply.parse(answer, chunk_size=500, page_rows=10, width_chars=80)
    assert not reply.tabular
    html = "\n".join(markdown_to_telegram_html(page.text) for page in reply.pages(None))
    assert "Explanation." in html and "1. Inspect" in html
    assert 'print(&quot;```literal```&quot;)' in html or 'print("```literal```")' in html
    assert "| raw | data |" in html and "```" in html


def test_literal_markdown_in_evidence_cells_is_not_reinterpreted():
    reply = PendingReply.parse("| Value |\n|---|\n| **literal** and `code` |", chunk_size=500,
                              page_rows=10, width_chars=80)
    html = markdown_to_telegram_html(reply.pages(None)[0].text)
    assert "**literal**" in html and "`code`" in html
