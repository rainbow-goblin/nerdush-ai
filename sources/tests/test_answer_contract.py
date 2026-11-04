"""Regression cases from the 1.0.90 inventory incident through the real agent."""

import json
from copy import deepcopy

import httpx
import pytest
from langchain_core.messages import ToolMessage
from langchain_openai import ChatOpenAI
from unittest.mock import AsyncMock

from nerdush.agent.answer_contract import validate_answer
from nerdush.presentation.answer import render_answer
from nerdush.topology2.identity import EntityReference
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
async def test_unstructured_final_is_repaired_using_all_78_retained_rows(runtime, preview_rows):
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
    model.unstructured_reply = True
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


async def test_repair_exhaustion_reports_failure_without_selecting_intermediate_data(runtime):
    agent, model, _ = fleet(runtime)
    model.malformed = True
    answer = await agent.respond("regression:failed", "Покажи таблицу хостов", request_id="failed-answer")
    assert "not the requested contract" not in answer and not answer.tables and not answer.result_refs
    assert all(f"host-{index:02d}" not in answer for index in range(78))
    summary = agent.request_timings.thread_summary("regression:failed")
    assert summary["failed"] == 1  # A persisted failure notice is not a successful answer.
    assert summary["contract_failed"] == 1
    assert summary["last_answer_contract"]["completion_status"] == "failed"
    assert len(model._seen) == 4


async def test_unknown_columns_and_fact_paths_are_checked_before_rendering(runtime):
    agent, _, _, service = runtime
    service.begin_scope("contract")
    payload = service.retain_report({"rows": [{"host": "node", "ram": None}], "columns": ["host", "ram"],
                                    "query_complete": False}, scope="contract")
    draft = agent.standard.answer_model.model_validate({
        "content": {"facts": [{"result_ref": payload["result_ref"], "key": "rows.0.missing", "label": "RAM"}]},
        "presentation": {"result_refs": [payload["result_ref"]], "columns": [{"key": "invented", "label": "Type"}]}})
    errors = validate_answer(draft, service, scope="contract")
    assert errors == ["unknown_column:invented", "invalid_fact_path:rows.0.missing"]
    draft.presentation.columns[0].key = "ram"
    draft.content.facts[0].key = "rows.0.ram"
    assert validate_answer(draft, service, scope="contract") == []
    service.release("contract")


@pytest.mark.parametrize('value', [
    EntityReference('Host',(),(('asset','asset:sha256:'+'a'*64),),'current-generation').token,
    EntityReference('Subnet',(('project','prod'),),(('key','192.0.2.0/24'),),'other-generation').token,
    'opaque | identifier\nwith ``` delimiters and עברית',
])
async def test_exact_code_fact_uses_retained_scalar_without_model_transcription(runtime,value):
    agent,_,_,service=runtime
    ref=service.retain_report({'rows':[{'identifier':value},{'identifier':'another row'}],
        'columns':['identifier'],'query_complete':True},scope='exact-code')['result_ref']
    before=deepcopy(service.result(ref,scope='exact-code'))
    draft=agent.standard.answer_model.model_validate({'content':{'facts':[{
        'result_ref':ref,'key':'rows.0.identifier','label':'Technical ID','requested':True,'display':'code'}]},
        'presentation':{'include_rows':False}})
    wire=agent.standard.encode_answer_transport(draft.model_dump())
    draft=agent.standard.decode_answer_transport(wire)
    draft=await agent.infrastructure_service.finalize_answer(draft,scope='exact-code')
    assert validate_answer(draft,service,scope='exact-code')==[]
    answer=render_answer(draft,service,scope='exact-code',settings=agent.settings.e0.presentation,
                         declaration=agent.settings.e0_declaration)
    assert value in answer and 'another row' not in answer
    assert not answer.tables and answer.result_refs==(ref,)
    assert ('````' in answer) if '```' in value else ('```' in answer)
    assert service.result(ref,scope='exact-code')==before


@pytest.mark.parametrize('requested,show_references,visible',[(False,False,False),(True,False,True),(False,True,True)])
async def test_internal_id_fact_needs_an_explicit_technical_display(runtime,requested,show_references,visible):
    agent,_,_,service=runtime
    value=EntityReference('Host',(),(('asset','asset:sha256:'+'b'*64),),'generation').token
    ref=service.retain_report({'rows':[{'identifier':value}],'columns':['identifier']},scope='id-fact')['result_ref']
    draft=agent.standard.answer_model.model_validate({'content':{'facts':[{
        'result_ref':ref,'key':'identifier','label':'ID','requested':requested}]},
        'presentation':{'include_rows':False,'show_references':show_references}})
    answer=render_answer(draft,service,scope='id-fact',settings=agent.settings.e0.presentation,
                         declaration=agent.settings.e0_declaration)
    assert (value in answer)==visible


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

