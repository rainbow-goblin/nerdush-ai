"""Reference reuse through actual provider serialization, Redis and graph views."""

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fakeredis.aioredis import FakeRedis
from langchain_core.messages import HumanMessage, SystemMessage

from nerdush.config import ReferenceContextSettings
from nerdush.models.reference_context import (
    ReferenceContext, ResponseBaseRepository, digest, reference_context_scope, prepare_reference_base,
)
from nerdush.models.response_continuation import response_continuation_scope
from nerdush.observability.llm_logging import llm_request_context, current_llm_usage
from nerdush.topology2.context_map import overview
from nerdush.topology2.repository import ResidentGraph

from test_response_continuation import (
    _registry, _reply, _invoke, _append, _loopback_responses, TOOLS,
)
from test_topology2_semantic import semantic_graph


def reference(text="catalogue and overview " * 300):
    """Keep complete reference bytes available for inline recovery and budgets."""
    return ReferenceContext(text, digest("catalogue"), digest(text), 256)


async def ask(model, manager, context, question="Question", *, tool_loop=False, tenant="tenant",
              system_message=None):
    """Mirror E0's reference scope without sharing personal history with the base."""
    messages = [system_message if system_message is not None else SystemMessage(content="Execution policy"),
                context.message(), HumanMessage(content=question)]
    with response_continuation_scope(enabled=True), reference_context_scope(context, manager, tenant):
        await prepare_reference_base(model)
        result = await _invoke(model.bind(tools=TOOLS), messages, 1)
        if tool_loop:
            _append(messages, result)
            result = await _invoke(model.bind(tools=TOOLS), messages, 2)
    return result


@pytest.mark.asyncio
async def test_shipped_prompt_keeps_static_prefix_and_reference_base_across_subjects(monkeypatch):
    """Exercise configured prompt layers, production cache marker and native SDK bytes."""
    from nerdush.agent.service import AgentService
    from nerdush.config import load_settings

    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    settings = load_settings(Path(__file__).parents[1] / "config.yml")
    persona = settings.agent.persona
    prompt = persona.execution_prompt(settings.llm.defaults.execution_levels["E0"].system_prompt,
                                      persona.resolve({}))
    registry = _registry()
    service = SimpleNamespace(models=registry, settings=settings.agent, system_prompt=prompt,
                              model_tools=[], enabled_collector_sources=frozenset())
    candidate = SimpleNamespace(model_name="test", connection_name="test")
    captured = []

    async def handle(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=_reply(len(captured), final=True))

    context = reference()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = registry.chat("test", options={"http_async_client": client})
        manager = ResponseBaseRepository(None, settings.agent.reference_context)
        prefixes = []
        questions = ["Translate this sentence.", "Show physical network adapters.", "Explain the saved NFS selection."]
        for question in questions:
            prefix = AgentService._static_system_message(service, candidate, system_prompt=prompt)
            prefixes.append(prefix)
            await ask(model, manager, context, question, system_message=prefix)
    assert all(prefix.content == prefixes[0].content for prefix in prefixes)
    assert prefixes[0].content[0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert len(captured) == 4  # One base creation, then one request per question.
    assert "instructions" in captured[0] and not captured[0].get("tools")
    assert all(body["previous_response_id"] == "resp_test_1" for body in captured[1:])
    assert all(body["tools"] == captured[1]["tools"] for body in captured[1:])
    for index, body in enumerate(captured[1:]):
        assert context.content not in json.dumps(body)
        assert questions[index] in json.dumps(body)
        assert all(question not in json.dumps(body) for question in questions if question != questions[index])
    system_items = [[item for item in body["input"] if item.get("role") in {"system", "developer"}]
                    for body in captured[1:]]
    assert system_items[0] and all(items == system_items[0] for items in system_items)


@pytest.mark.asyncio
async def test_native_tcp_questions_fork_same_reference_and_keep_tools_local(monkeypatch):
    """Transmit reference once, fork each question, then continue its own result."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    def reply(index, payload):
        return 200, _reply(index, final="instructions" in payload)

    async with _loopback_responses(reply) as (url, captured):
        model = _registry(base_url=url).chat("test", options={"timeout": 5, "max_tokens": 16384,
            "reasoning": {"effort": "low", "summary": "auto"}})
        manager = ResponseBaseRepository(None, ReferenceContextSettings(creation_reasoning_effort="none"))
        context = reference()
        try:
            with llm_request_context("base-and-branches"):
                await ask(model, manager, context, "Private question A", tool_loop=True)
                await ask(model, manager, context, "Private question B")
                usage = current_llm_usage()
        finally:
            model.root_client._client.close()
            await model.root_async_client._client.aclose()
    bodies = [json.loads(body) for body, _ in captured]
    assert len(bodies) == 4
    assert context.content in json.dumps(bodies[0])
    assert "Private question" not in json.dumps(bodies[0])
    assert not bodies[0].get("tools") and bodies[0]["store"] is True
    assert bodies[0]["reasoning"] == {"effort": "none"}
    assert bodies[1]["reasoning"] == {"effort": "low", "summary": "auto"}
    assert bodies[0]["max_output_tokens"] == 256
    assert bodies[1]["max_output_tokens"] == 16384
    assert bodies[1]["previous_response_id"] == bodies[3]["previous_response_id"] == "resp_test_1"
    assert bodies[2]["previous_response_id"] == "resp_test_2"
    assert bodies[2]["input"] == [{"type": "function_call_output", "call_id": "call_test_2", "output": "verified result"}]
    assert all(context.content not in json.dumps(body) for body in bodies[1:])
    assert "Private question A" not in json.dumps(bodies[3])
    assert usage["http_requests"] == 4
    assert usage["prompt_tokens"] == 400  # Base creation is counted as well.


@pytest.mark.asyncio
async def test_redis_restart_concurrency_content_account_and_tenant_isolation():
    """Restore unchanged bases; never reuse another content/account/tenant base."""
    captured = []

    async def handle(request):
        payload = json.loads(request.content)
        captured.append(payload)
        return httpx.Response(200, json=_reply(len(captured), final="instructions" in payload))

    redis = FakeRedis(decode_responses=True)
    policy = ReferenceContextSettings()
    context = reference()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client})
        first = ResponseBaseRepository(redis, policy)
        await asyncio.gather(*(ask(model, first, context, f"Question {i}") for i in range(5)))
        assert sum("instructions" in body for body in captured) == 1
        restarted = ResponseBaseRepository(redis, policy)
        await ask(model, restarted, context, "After restart")
        assert sum("instructions" in body for body in captured) == 1
        await ask(model, restarted, replace(context, catalogue_hash=digest("new catalogue")), "New catalogue")
        await ask(model, restarted, reference("new map"), "New graph")
        await ask(model, restarted, reference("new map"), "Other tenant", tenant="other")
        second_model = _registry().chat("test", options={"http_async_client": client, "temperature": 0})
        await ask(second_model, restarted, reference("new map"), "Other model settings")
        assert sum("instructions" in body for body in captured) == 5
        keys = await redis.keys(policy.redis_prefix + ":*")
        for key in keys:
            entry = json.loads(await redis.get(key))
            assert set(entry) == {"response_id", "created_at", "catalogue_hash", "map_hash"}
            assert "Question" not in json.dumps(entry) and context.content not in json.dumps(entry)
        # Provider retention is distinct from prompt-cache retention.
        key = first.key(model.nerdush_base_identity, "tenant")
        stale = json.loads(await redis.get(key))
        stale["created_at"] = time.time() - policy.retention_seconds - 1
        await redis.set(key, json.dumps(stale))
        before = len(captured)
        await ask(model, ResponseBaseRepository(redis, policy), reference("new map"), "Expired")
        assert len(captured) == before + 2
    await redis.aclose()


@pytest.mark.asyncio
async def test_base_creation_failure_uses_complete_input_once_per_question():
    """A failed optimization cannot remove data or retry base creation in a loop."""
    captured = []

    async def handle(request):
        payload = json.loads(request.content)
        captured.append(payload)
        if "instructions" in payload:
            return httpx.Response(400, json={"error": {"message": "base unavailable", "type": "invalid_request_error"}})
        return httpx.Response(200, json=_reply(len(captured)))

    context = reference()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client})
        await ask(model, ResponseBaseRepository(None, ReferenceContextSettings()), context, tool_loop=True)
    assert len(captured) == 3
    assert context.content in json.dumps(captured[1])
    assert "previous_response_id" not in captured[1]
    assert captured[2]["previous_response_id"] == "resp_test_2"


@pytest.mark.asyncio
async def test_rejected_branch_rebuilds_base_without_repeating_deterministic_tool():
    """Recover an expired chain with all collected evidence in one bounded retry."""
    from langchain.agents import create_agent
    from langchain.agents.structured_output import ToolStrategy
    from langchain_core.tools import tool
    from pydantic import BaseModel
    from nerdush.agent.model_pipeline import ModelCallCandidate, ModelCallPipelineMiddleware
    from nerdush.config import ConversationSegmentSettings

    class Final(BaseModel):
        text: str

    acquired, captured = [], []

    @tool
    async def lookup() -> str:
        """Acquire the source once even if provider-side continuation expires."""
        acquired.append(1)
        return "complete source result"

    async def handle(request):
        payload = json.loads(request.content)
        captured.append(payload)
        index = len(captured)
        if index == 3:
            return httpx.Response(404, json={"error": {"param": "previous_response_id",
                "code": "previous_response_not_found", "message": "expired"}})
        response = _reply(index, final="instructions" in payload)
        if index == 5:
            response["output"][0].update(name="Final", arguments='{"text":"OK"}')
        return httpx.Response(200, json=response)

    context = reference()
    redis = FakeRedis(decode_responses=True)
    manager = ResponseBaseRepository(redis, ReferenceContextSettings())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client})
        candidate = ModelCallCandidate(label="test@test", model_name="test", connection_name="test", model=model,
            static_system_message=SystemMessage(content="Execution policy"), context_length=1_000_000, max_output_tokens=4096)
        agent = create_agent(model=model, tools=[lookup], response_format=ToolStrategy(Final, handle_errors=False),
            middleware=[ModelCallPipelineMiddleware([candidate], tools=[lookup], answer_schema=Final,
                budget_settings=ConversationSegmentSettings())])
        with llm_request_context("base-recovery"), response_continuation_scope(enabled=True), \
                reference_context_scope(context, manager, "tenant"):
            result = await agent.ainvoke({"messages": [context.message(), HumanMessage(content="Question")]})
    assert result["structured_response"].text == "OK"
    assert acquired == [1] and len(captured) == 5
    assert captured[1]["previous_response_id"] == "resp_test_1"
    assert captured[4]["previous_response_id"] == "resp_test_4"
    assert any(item.get("output") == "complete source result" for item in captured[4]["input"])
    assert all("id" not in item and item.get("type") != "reasoning" for item in captured[4]["input"])
    assert context.content not in json.dumps(captured[4])
    entry = json.loads(await redis.get(manager.key(model.nerdush_base_identity, "tenant")))
    assert entry["response_id"] == "resp_test_4"
    await redis.aclose()


def test_overview_preserves_direction_unknowns_exact_nfs_and_generation():
    """Consume existing semantic meaning; never infer a physical LLDP link."""
    snapshot = semantic_graph()
    before = len(snapshot.hosts)
    data = overview(ResidentGraph(snapshot, "generation", "source-time"))
    assert data["metadata"]["generation"] == "generation"
    assert data["metadata"]["collected_at"] == "source-time"
    assert len(data["hosts"]["rows"]) == before == len(snapshot.hosts)
    rows = [dict(zip(data["placements"]["columns"], row)) for row in data["placements"]["rows"]]
    assert any(row["guest"] == "worker20-hpc" and row["hypervisor"] == "pve1" for row in rows)
    mounts = [dict(zip(data["nfs_mounts"]["columns"], row)) for row in data["nfs_mounts"]["rows"]]
    assert {row["authority"] for row in mounts} == {"cpb-stor.evogrid.internal", "cpb-store.evogene.secure"}
    assert sum(len(row["clients"]) for row in mounts) == len(snapshot.indexes.semantic.view.nfs_mounts)
    links = [dict(zip(data["lldp_observations"]["columns"], row)) for row in data["lldp_observations"]["rows"]]
    assert links[0]["local_host"] == "pve1" and links[0]["reported_system"] == "worker20-hpc"
    assert overview(ResidentGraph(snapshot, "generation", "source-time")) == data



def test_reference_is_counted_by_model_budget_including_stored_acknowledgement():
    """A small wire payload cannot bypass the actual input-window budget."""
    from nerdush.agent.budget_middleware import ModelInputBudgetMiddleware
    from nerdush.config import ConversationSegmentSettings
    from nerdush.context_budget import ModelInputBudgetExceeded
    budget = ModelInputBudgetMiddleware(ConversationSegmentSettings(), [], context_length=16384)
    assert budget.remaining_tokens([reference("x" * 60).message()]) == budget.remaining_tokens([HumanMessage(content="x" * 60)]) - 256
    with pytest.raises(ModelInputBudgetExceeded):
        budget.check_messages([reference("x" * 100000).message()])


def test_overview_keeps_source_observation_times_separate_from_collection_time():
    """Unknown time stays unknown and coverage profiles decode without losses."""
    from nerdush.topology2.class_factory import from_mapping
    from nerdush.topology2.records import SourceEvidence
    snapshot = semantic_graph()
    host = next(iter(snapshot.hosts.values()))
    host.sources["test"] = from_mapping(SourceEvidence, {
        "metadata": {"state": "partial", "observed_at": "original-source-time", "attempted_at": "later-attempt"},
        "coverage": {"network": {"state": "partial", "complete": False}},
    })
    data = overview(ResidentGraph(snapshot, "generation", "collection-time"))
    row = next(dict(zip(data["source_coverage"]["columns"], row)) for row in data["source_coverage"]["rows"])
    assert data["observation_times"][row["observed_at_index"]] == "original-source-time"
    assert data["observation_times"][row["attempted_at_index"]] == "later-attempt"
    assert data["coverage_profiles"][row["coverage_profile"]] == {"network": {"state": "partial", "complete": False}}
    assert "collection-time" not in data["observation_times"]



@pytest.mark.asyncio
@pytest.mark.parametrize("override", [{"store": False}, {"previous_response_id": "resp_external"}])
async def test_sdk_late_context_overrides_keep_complete_input_and_skip_base(override):
    """Caller-owned extra JSON must not become an incompatible saved lineage."""
    captured = []
    async def handle(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=_reply(len(captured)))
    context = reference()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client, "extra_body": override})
        await ask(model, ResponseBaseRepository(None, ReferenceContextSettings()), context)
    assert len(captured) == 1 and context.content in json.dumps(captured[0])
    for key, value in override.items():
        assert captured[0][key] == value


@pytest.mark.asyncio
async def test_http_comparison_preserves_actual_sdk_extra_body_encoding():
    """Counterfactual sizes use provider JSON after SDK option transformations."""
    from nerdush.models.response_continuation import CONTINUATION_METADATA
    bodies, comparisons = [], []
    async def handle(request):
        bodies.append(request.content)
        comparisons.append(request.extensions.get(CONTINUATION_METADATA))
        return httpx.Response(200, json=_reply(len(bodies)))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = _registry().chat("test", options={"http_async_client": client, "extra_body": {"custom_flag": "тест"}}).bind(tools=TOOLS)
        messages = [SystemMessage(content="static " * 1000), HumanMessage(content="Question")]
        with response_continuation_scope(enabled=True):
            first = await _invoke(model, messages, 1)
            _append(messages, first)
            await _invoke(model, messages, 2)
        with response_continuation_scope(enabled=False):
            await _invoke(model, messages, 3)
    assert comparisons[1]["full_body_bytes"] == len(bodies[2])
    assert json.loads(bodies[1])["custom_flag"] == "тест"
    assert "extra_body" not in json.loads(bodies[1])



@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [429, 503, "timeout"])
async def test_base_provider_failure_uses_existing_fallback_without_duplicate_primary(failure):
    """An auxiliary base failure consumes one provider attempt, not another timeout."""
    from types import SimpleNamespace
    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain_core.messages import AIMessage
    from nerdush.agent.model_pipeline import ModelCallCandidate, ModelCallPipelineMiddleware
    from nerdush.config import ConversationSegmentSettings, RetrySettings
    captured, handled = [], []
    async def handle(request):
        captured.append(json.loads(request.content))
        if failure == "timeout":
            raise httpx.ReadTimeout("provider timeout", request=request)
        return httpx.Response(failure, json={"error": {"type": "provider_error", "message": "unavailable"}})
    context = reference()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        primary = _registry().chat("test", options={"http_async_client": client})
        backup = SimpleNamespace(label="backup")
        def candidate(model, label):
            return ModelCallCandidate(label=label, model_name=label, connection_name=label, model=model,
                static_system_message=SystemMessage(content="policy"), context_length=1_000_000, max_output_tokens=4096)
        pipeline = ModelCallPipelineMiddleware([candidate(primary, "primary"), candidate(backup, "backup")],
            tools=[], budget_settings=ConversationSegmentSettings(), retry_settings=RetrySettings(provider_max_attempts=1))
        async def invoke(request):
            handled.append(request.model)
            assert request.model is backup
            assert any(message.content == context.content for message in request.messages)
            return ModelResponse(result=[AIMessage(content="backup answer")])
        with llm_request_context("base-provider-failure"), response_continuation_scope(enabled=True), \
                reference_context_scope(context, ResponseBaseRepository(None, ReferenceContextSettings()), "tenant"):
            result = await pipeline.awrap_model_call(ModelRequest(model=primary,
                messages=[context.message(), HumanMessage(content="Question")]), invoke)
    assert result.result[0].content == "backup answer"
    assert handled == [backup] and len(captured) == 1
