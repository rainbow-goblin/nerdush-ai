"""Direct language, real subprocess framing, and shared request/result boundaries."""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from nerdush.agent.livestatus_tool import register_livestatus_tools
from nerdush.agent.presentation import (
    AnswerContent,
    AnswerDraft,
    Presentation,
    render_answer,
)
from nerdush.agent.topology2_tool import graph_scope
from nerdush.config import LivestatusQuerySettings, ToolLoggingSettings, load_settings
from nerdush.lql import LivestatusQueryService, prepare_lql
from nerdush.tool_runtime import tool_request_scope
from test_agent_service import ScriptedModel
from test_agent_service import runtime as runtime  # noqa: PLC0414
from test_topology2_query import environment as environment  # noqa: PLC0414


@pytest.mark.parametrize("query", [
    "COMMAND [123] SCHEDULE_HOST_CHECK;alpha;123", "GET hosts\n\nCOMMAND evil",
    "GET hosts\nGET services", "GET hosts\nFilter: name = alpha\rCOMMAND evil",
    "GET hosts\nFilter: name = alpha\x00", "GET hosts\n \nGET services",
])
def test_only_one_get_crosses_the_transport_boundary(query):
    with pytest.raises(ValueError):
        prepare_lql(query, LivestatusQuerySettings())


def test_language_expressions_pass_through_without_table_or_semantic_whitelists():
    query = ("GET future_table\nColumns: labels rrddata:load:load1.max,1,*:1:2:1\n"
             "Filter: performance_data > 'load one' 5\nFilter: labels = location dc1\n"
             "Or: 2\nNegate:\nStats: state = 2\nStats: state = 3\nStatsOr: 2\n"
             "OrderBy: performance_data.load1 desc\nWaitTimeout: 50")
    lines, metadata = prepare_lql(query, LivestatusQuerySettings())
    assert lines[:len(query.splitlines())] == query.splitlines()
    assert not any(line.startswith("Limit:") for line in lines)
    assert lines.index("ColumnHeaders: on") > lines.index("StatsOr: 2")
    assert metadata["stats"] == ["state = 2", "state = 3"]


def test_protocol_is_normalized_and_core_time_is_capped():
    lines, _ = prepare_lql("GET services\r\nOutputFormat: python\r\nResponseHeader: off\r\n"
                           "ColumnHeaders: off\r\nKeepAlive: on\r\nTimelimit: 100\r\nStats: state = 2\r\n",
                           LivestatusQuerySettings(timelimit_seconds=7))
    assert "OutputFormat: python" not in lines and "KeepAlive: on" not in lines
    assert lines.count("ResponseHeader: fixed16") == 1
    assert lines[-7:] == ["Timelimit: 7", "OutputFormat: json", "ResponseHeader: fixed16",
                          "KeepAlive: off", "ColumnHeaders: on", "", ""]


def test_query_size_is_a_byte_bound():
    with pytest.raises(ValueError, match="query_bytes_limit"):
        prepare_lql("GET hosts\nFilter: name = " + "я" * 200,
                    LivestatusQuerySettings(max_query_bytes=256))


def client_with_program(tmp_path, body, *, status=200, declared=None, suffix=b"", timeout=2):
    if not isinstance(body, bytes):
        body = json.dumps(body, ensure_ascii=False).encode()
    header = f"{status} {len(body) if declared is None else declared:11d}\n".encode()
    assert len(header) == 16
    program = tmp_path / "socat-test"
    request_file = tmp_path / "request"
    program.write_text(f"#!{sys.executable}\nimport sys\n"
                       f"open({str(request_file)!r}, 'wb').write(sys.stdin.buffer.read())\n"
                       f"sys.stdout.buffer.write({header + body + suffix!r})\n")
    program.chmod(0o700)
    return LivestatusQueryService("/unused", LivestatusQuerySettings(
        socat_binary=str(program), timeout_seconds=timeout)), request_file


async def test_unicode_response_and_headers_are_lossless_over_real_pipes(tmp_path):
    service, request = client_with_program(tmp_path, [["host_name", "description", "performance_data"],
                                                    ["сервер", "CPU load", {"load1": 8.5}]])
    result = await service.query("GET services\nColumns: host_name description performance_data")
    assert result["rows"] == [{"host_name": "сервер", "description": "CPU load",
                               "performance_data": {"load1": 8.5}}]
    assert result["query_complete"] is True
    assert request.read_text().endswith("ColumnHeaders: on\n\n")
    assert "Limit:" not in request.read_text()


async def test_core_diagnostic_is_text_even_when_output_format_is_json(tmp_path):
    service, _ = client_with_program(tmp_path, "Unknown column: лишнее".encode(), status=400)
    result = await service.query("GET services\nColumns: nonexistent")
    assert result["status"] == 400 and "Unknown column: лишнее" in result["error"]
    assert result["query_complete"] is False and "rows" not in result


@pytest.mark.parametrize("body,declared,suffix,error", [
    ([["name"], ["alpha"]], 1, b"", "unexpected body length"),
    (b"not-json", None, b"", "did not answer with JSON"),
    ([["name"], ["alpha", "extra"]], None, b"", "unexpected column count"),
    ([["name", "name"], ["alpha", "beta"]], None, b"", "duplicate column names"),
    ([["name"]], 1000000, b"", "response_bytes_limit"),
])
async def test_invalid_and_oversized_frames_never_become_partial_evidence(tmp_path, body, declared, suffix, error):
    service, _ = client_with_program(tmp_path, body, declared=declared, suffix=suffix)
    service.settings.max_response_bytes = 1024
    result = await service.query("GET hosts\nColumns: name")
    assert error in result["error"] and "rows" not in result


@pytest.mark.parametrize("query,response,complete", [
    ("GET services\nStats: state = 2", [["stats_1"], [10000]], True),
    ("GET services\nStats: state = 2\nLimit: 20", [["stats_1"], [5]], False),
    ("GET hosts\nColumns: name\nLimit: 2", [["name"], ["a"], ["b"]], False),
    ("GET hosts\nColumns: name\nLimit: 3", [["name"], ["a"], ["b"]], True),
    ("GET hosts\nColumns: name", [["name"]], True),
])
async def test_output_row_count_and_stats_input_coverage_are_distinct(tmp_path, query, response, complete):
    service, _ = client_with_program(tmp_path, response)
    result = await service.query(query)
    assert result["query_complete"] is complete
    assert result["row_count"] == len(response) - 1


@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_or_deadline_kills_and_reaps_socat(tmp_path, cancel):
    program, pid_file = tmp_path / "socat-hang", tmp_path / "pid"
    program.write_text(f"#!{sys.executable}\nimport os,time\n"
                       f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    program.chmod(0o700)
    service = LivestatusQueryService("/unused", LivestatusQuerySettings(
        socat_binary=str(program), timeout_seconds=2 if cancel else .1))
    task = asyncio.create_task(service.query("GET hosts\nColumns: name"))
    async with asyncio.timeout(2):
        while not pid_file.exists():
            await asyncio.sleep(.01)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert "deadline exceeded" in (await task)["error"]
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


async def test_deadline_includes_waiting_for_a_slot():
    service = LivestatusQueryService("/unused", LivestatusQuerySettings(timeout_seconds=.02))
    service.reader._semaphore = asyncio.Semaphore(0)
    result = await service.query("GET hosts")
    assert "deadline exceeded" in result["error"]


class Data:
    calls = 0

    async def query(self, query):
        self.calls += 1
        return {"source": "livestatus", "query_language": "lql", "query_complete": True,
                "rows": [{"name": "monitoring-only-" + str(i)} for i in range(5)], "row_count": 5}


def registered(environment, data=None):
    results = environment[0]
    return register_livestatus_tools(data or Data(), results, settings=LivestatusQuerySettings(),
                                     tool_logging=ToolLoggingSettings(), tool_result_encoding="json")[0]


async def test_full_result_uses_shared_scope_and_renderer_without_graph_reads(environment):
    tool = registered(environment)
    results = environment[0]
    with tool_request_scope("direct") as state:
        scope = graph_scope()
        result = json.loads(await tool.ainvoke({"query": "GET hosts\nColumns: name"}))
        assert len(result["rows"]) == 2 and result["total_rows"] == 5
        draft = AnswerDraft(content=AnswerContent(), presentation=Presentation(
            kind="table", result_refs=[result["result_ref"]]))
        answer = render_answer(draft, results, scope=scope, language="ru")
        assert all("monitoring-only-" + str(i) in answer for i in range(5))
        assert "не проверено" not in answer and "Проблемные" not in answer
        assert len(state.calls) == state.model_tool_calls == 1
        with pytest.raises(Exception, match="result_expired_or_unknown"):
            results.result(result["result_ref"], scope="other")
        results.release(scope)
        assert not results.results
    assert not environment[3]  # No Checkmk graph hydration.


async def test_source_switch_and_tool_budget_apply_before_transport(environment):
    data = Data()
    tool = registered(environment, data)
    with tool_request_scope("off", enabled_collector_sources={"cache"}):
        result = json.loads(await tool.ainvoke({"query": "GET hosts"}))
        assert result["error"] == "collector_source_disabled" and data.calls == 0
    with tool_request_scope("limited", max_model_tool_calls=1):
        await tool.ainvoke({"query": "GET hosts"})
        result = json.loads(await tool.ainvoke({"query": "GET services"}))
        assert result["error"] == "model_tool_call_reserved_for_evidence_parts" and data.calls == 1


async def test_small_model_window_keeps_the_full_result_reference(environment):
    tool = registered(environment)
    with tool_request_scope("small", evidence_part_tokens=64) as state:
        state.model_input_available_tokens = 80
        result = json.loads(await tool.ainvoke({"query": "GET hosts"}))
        assert result["format"] == "evidence-parts-v1"
        assert result["result_ref"] in environment[0].results
        assert "do not call the tool again" in result["instruction"]


def test_configuration_loads_the_language_and_direct_tool_can_be_disabled(monkeypatch):
    from nerdush.bootstrap import build_container

    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "123456:test-token")
    settings = load_settings(Path(__file__).parents[1] / "config.yml")
    container = build_container(settings)
    description = container.agent._tools_by_name["query_livestatus"].description
    assert "GET columns" in description and "StatsOr" in description and "performance_data > load1 5" in description
    assert "response 8388608 bytes" in description
    assert container.agent.schema_hash == container.understanding_cache.semantic_catalog_hash
    settings.agent.livestatus_query.enabled = False
    assert "query_livestatus" not in {tool.name for tool in build_container(settings).agent.tools}


class LQLModel(ScriptedModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if "ROUTING ONLY" not in messages[0].text and not any(isinstance(m, ToolMessage) for m in messages):
            self._seen.append(list(messages))
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[{
                "name": "query_livestatus", "id": "lql-1",
                "args": {"query": "GET hosts\nColumns: name"}}]))])
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


async def test_actual_executor_accepts_direct_lql_and_renders_every_retained_row(runtime):
    agent, _, sessions, results = runtime
    model, data = LQLModel(query=True), Data()
    agent.models.instance = model
    tool = register_livestatus_tools(data, results, settings=LivestatusQuerySettings(),
                                     tool_logging=ToolLoggingSettings(), tool_result_encoding="json")[0]
    agent.tools.append(tool)
    agent._tools_by_name[tool.name] = tool
    answer = await agent.respond("telegram:1:2:lql", "List monitoring hosts", request_id="lql-loop")
    assert all("monitoring-only-" + str(i) in answer for i in range(5))
    assert data.calls == 1 and len(model._seen) == 3
    sessions.append_turn.assert_awaited_once()
    assert not results.results and not results.active_scopes


async def test_limited_lql_coverage_is_rendered_even_when_the_model_omits_it(environment):
    results = environment[0]
    result = {"source": "livestatus", "query_language": "lql", "rows": [{"stats_1": 5}],
              "query_complete": False, "coverage": {"selection": "limited", "input_limit": "20"}}
    with tool_request_scope("coverage"):
        scope = graph_scope()
        reference = results.retain_report(result, scope=scope)["result_ref"]
        draft = AnswerDraft(content=AnswerContent(), presentation=Presentation(kind="table", result_refs=[reference]))
        answer = render_answer(draft, results, scope=scope, language="en")
        assert "limited" in answer and "20" in answer and "not checked" not in answer
