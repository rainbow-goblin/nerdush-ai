"""Provider-facing contract and normalization of the observed production failures."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.intent import InformationRequest, RequestUnderstanding
from nerdush.agent.topology2_tool import register_topology2_tools
from nerdush.config import ToolLoggingSettings
from nerdush.tool_runtime import tool_request_scope
from test_topology2_query import (
    environment as environment,  # noqa: PLC0414 - pytest fixture export
)


def registered(environment, **logging_settings):
    """Use the real service and collector, without monitoring transport reads."""
    service, repository, *_ = environment
    return register_topology2_tools(
        repository,
        service=service,
        limits=service.limits,
        tool_logging=ToolLoggingSettings(**logging_settings),
        tool_result_encoding="compact",
    )[0]


async def test_flat_call_and_oversized_preview_do_not_repeat_sql(environment, caplog):
    query_tool = registered(environment)
    with tool_request_scope("normalized") as state, caplog.at_level(logging.INFO):
        message = await query_tool.ainvoke(
            {
                "type": "tool_call",
                "id": "flat-call",
                "name": "query_topology2",
                "args": {
                    "sql": "SELECT name FROM hosts ORDER BY name",
                    "page_size": 100,
                },
            }
        )
        result = json.loads(message.content)
        assert result["row_count"] == 3 and result["pages"] == 2
        assert len(result["rows"]) == 2
        assert len(state.calls) == 1 and state.calls[0].evidence_id
        assert state.model_tool_calls == 1
        assert message.status == "success"
        assert any(
            "missing_request_wrapper" in record.message for record in caplog.records
        )
    assert not environment[3]  # Static SQL does not read monitoring.


async def test_pre_execution_validation_failure_is_profiled_and_redacted(
    environment, caplog
):
    query_tool = registered(environment, content=False)
    with tool_request_scope("invalid") as state, caplog.at_level(logging.INFO):
        message = await query_tool.ainvoke(
            {
                "type": "tool_call",
                "id": "invalid-call",
                "name": "query_topology2",
                "args": {
                    "request": {
                        "sql": "SELECT 'private-value'",
                        "unexpected": "private-value",
                    }
                },
            }
        )
        assert message.status == "error"
        assert json.loads(message.content)["error"] == "invalid_tool_arguments"
        assert len(state.calls) == 1 and state.model_tool_calls == 1
        assert state.calls[0].evidence_id
        assert not environment[0].results
    assert "private-value" not in caplog.text
    assert '"error_code": "invalid_tool_arguments"' in caplog.text


def test_tool_schema_and_description_share_configured_bound(environment):
    query_tool = registered(environment)
    schema = query_tool.args_schema.model_json_schema()
    assert schema["required"] == ["request"]
    size = schema["$defs"]["DeliveryPlan"]["properties"]["page_size"]["anyOf"][0]
    assert size["maximum"] == environment[0].limits.page_size
    assert '"request":{"operation":"query"' in query_tool.description
    assert "request at most 2" in query_tool.description
    assert "do NOT continue just to inspect every row" in query_tool.description


def test_classifier_preserves_physical_qualifier_without_inventing_scope():
    understanding = RequestUnderstanding.model_validate(
        {
            "information_needed": [
                {
                    "information_kind": "hardware",
                    "scope": "physical",
                    "subject": "servers",
                    "parameters": {"existing": True},
                }
            ]
        }
    )
    item = understanding.information_needed[0]
    assert item.scope == "auto"
    assert item.subject == "servers"
    assert item.parameters == {"existing": True, "scope_qualifier": "physical"}
    assert (
        InformationRequest(information_kind="hardware", scope="fleet").scope == "fleet"
    )


async def test_live_crit_command_uses_the_sql_api(environment, monkeypatch):
    """The direct command must use the same migrated API as the NLP action."""
    from nerdush.telegram import handlers

    service, repository, _, calls, _ = environment
    reply = AsyncMock()
    monkeypatch.setattr(handlers, "_reply_text_chunks", reply)
    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=AsyncMock()))
    context = SimpleNamespace(
        args=[],
        application=SimpleNamespace(
            bot_data={
                "container": SimpleNamespace(
                    topology2=repository, query_service=service
                ),
            }
        ),
    )
    await handlers.live_crit_command(update, context)
    reply.assert_awaited_once()
    assert "Critical Check_MK services" in reply.await_args.args[1]
    assert len(calls) == 1 and not service.results
    update.effective_message.reply_text.assert_not_awaited()
