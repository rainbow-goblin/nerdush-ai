"""Regression cases from the 1.0.90 inventory incident through the real agent."""

import json
from copy import deepcopy

import httpx
import pytest
from langchain_core.messages import ToolMessage
from langchain_openai import ChatOpenAI
from unittest.mock import AsyncMock

from nerdush.agent.answer_contract import validate_answer
from test_agent_service import runtime as runtime  # noqa: PLC0414


def fleet(runtime):
    agent, model, _, service = runtime
    template = next(iter(agent.topology2.snapshot.hosts.values()))
    hosts = {}
    for index in range(78):
        host = deepcopy(template)
        host.name = f"host-{index:02d}"
        host.asset = f"asset:sha256:{index:064x}"
        host.machine_type = "virtual" if index % 2 else "physical"
        host.device_type = "server" if index > 3 else None
        host.checkmk_address = f"192.0.2.{index}" if index else None
        hosts[host.asset] = host
    agent.topology2.snapshot.hosts = hosts
    service.limits.page_size = 50
    model.query = True
    model.query_plan = {"query": "MATCH (h:Host) RETURN h.name AS host,h.machine_type AS machine_type,"
                        "h.device_type AS device_type,h.checkmk_address AS ip ORDER BY toLower(host),host"}
    return agent, model, service


@pytest.mark.parametrize("preview_rows", [0, 50])
@pytest.mark.parametrize("structured", [False, True])
async def test_missing_table_is_repaired_using_all_78_retained_rows(runtime, preview_rows, structured):
    agent, model, service = fleet(runtime)
    query = agent.infrastructure_service.query

    async def source(*args, **kwargs):
        result = await query(*args, **kwargs)
        if preview_rows == 0:
            result["rows"] = []
            result["preview"] = {"returned_rows": 0, "total_rows": 78, "offset": 0,
                                 "complete": False, "status": "partial"}
            result["preview_complete"] = False
        return result

    agent.infrastructure_service.query = AsyncMock(side_effect=source)
    model.plain_reply = "Готово — таблица хостов. Показано только 50 строк."
    model.unstructured_reply = not structured
    model.repair_answer = True
    answer = await agent.respond("regression:78", "Сделай алфавитную таблицу хостов с типом и IP", request_id="repair-78")
    assert all(f"host-{index:02d}" in answer for index in range(78))
    assert sum(table.rows for table in answer.tables) == 78 and answer.delivery == "page"
    assert model.plain_reply not in answer
    assert len(model._seen) == 3 and agent.infrastructure_service.query.await_count == 1
    envelope = json.loads(next(message.content for message in model._seen[1]
                               if isinstance(message, ToolMessage) and message.name == "query_infrastructure"))
    assert envelope["preview"]["returned_rows"] == preview_rows
    assert envelope["preview"]["total_rows"] == 78
    assert envelope["coverage"]["objects"] == "complete"
    assert envelope["coverage"]["fields"] == "partial"
    last = agent.request_timings.thread_summary("regression:78")["last_answer_contract"]
    assert last == {"completion_status": "repaired", "answer_repairs": 1, "rendered_rows": 78}
    assert not service.results


async def test_repair_exhaustion_delivers_valid_retained_selection_without_false_prose(runtime):
    agent, model, _ = fleet(runtime)
    model.plain_reply = "Готово — все хосты здоровы."
    answer = await agent.respond("regression:failed", "Покажи таблицу хостов", request_id="failed-answer")
    assert "Готово" not in answer and sum(table.rows for table in answer.tables) == 78
    summary = agent.request_timings.thread_summary("regression:failed")
    assert summary["failed"] == 0  # Turn persistence succeeded; assembly did not.
    assert summary["contract_failed"] == 0
    assert summary["last_answer_contract"]["completion_status"] == "repaired"
    assert len(model._seen) == 4


async def test_unknown_columns_and_fact_paths_are_checked_before_rendering(runtime):
    agent, _, _, service = runtime
    service.begin_scope("contract")
    payload = service.retain_report({"rows": [{"host": "node", "ram": None}], "columns": ["host", "ram"],
                                    "query_complete": False}, scope="contract")
    draft = agent.standard.answer_model.model_validate({
        "content": {"facts": [{"result_ref": payload["result_ref"], "key": "rows.0.missing", "label": "RAM"}]},
        "presentation": {"result_refs": [payload["result_ref"]], "columns": [{"key": "invented", "label": "Type"}]}})
    errors = validate_answer(draft, service, scope="contract", user_text="Table", formats=agent.settings.e0.presentation.message_formats)
    assert errors == ["unknown_column:invented", "invalid_fact_path:rows.0.missing"]
    draft.presentation.columns[0].key = "ram"
    draft.content.facts[0].key = "rows.0.ram"
    assert validate_answer(draft, service, scope="contract", user_text="Table", formats=agent.settings.e0.presentation.message_formats) == []
    service.release("contract")


async def test_real_openai_binding_sends_and_consumes_the_shared_terminal_schema(runtime):
    """Intercept real adapter HTTP; verify execution rather than a prompt assertion."""
    agent, _, _, _ = runtime
    captured = []

    async def transport(request):
        body = json.loads(request.content)
        captured.append(body)
        tools = {tool["function"]["name"]: tool["function"] for tool in body["tools"]}
        assert {"query_infrastructure", agent.standard.answer_transport_model.__name__} == set(tools)
        assert body["tool_choice"] == "required"
        if len(captured) == 1:
            name, args = "query_infrastructure", {"query": "MATCH (h:Host) RETURN h.name AS host ORDER BY host"}
        else:
            result = json.loads(next(item["content"] for item in reversed(body["messages"]) if item["role"] == "tool"))
            name = agent.standard.answer_transport_model.__name__
            args = agent.standard.encode_answer_transport({"presentation": {"kind": "table", "result_refs": [result["result_ref"]]}})
        return httpx.Response(200, json={"id": "chatcmpl-contract", "object": "chat.completion", "created": 1790000000,
            "model": "contract-model", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [{"id": f"call-{len(captured)}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}]}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        model = ChatOpenAI(model="contract-model", api_key="test-only", base_url="https://contract.invalid/v1",
                           http_async_client=client, max_retries=0, use_responses_api=False)
        agent.models.chat = lambda *args, **kwargs: model
        answer = await agent.respond("adapter:contract", "Show hosts in a table", request_id="adapter-contract")
    assert len(captured) == 2 and all(name in answer for name in ("alpha", "beta", "gamma"))
    assert agent.request_timings.thread_summary("adapter:contract")["last_answer_contract"]["completion_status"] == "valid"

