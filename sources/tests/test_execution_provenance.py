from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.provenance import (
    build_execution_manifest,
    is_execution_provenance_query,
    render_execution_manifest,
)
from nerdush.agent.service import AgentService
from nerdush.config import AgentSettings
from nerdush.routing import RouteDecision


class _Models:
    defaults = SimpleNamespace(
        system_prompt="STATIC",
        options={},
        temperature=None,
        mode="tool_agent",
    )

    # Resolve chat candidates.
    def resolve_chat_candidates(self, *_args, **_kwargs):
        return []


# Set up the test scenario for sessions.
def _sessions(manifest: dict) -> SimpleNamespace:
    return SimpleNamespace(
        load=AsyncMock(return_value=[]),
        load_context=AsyncMock(return_value={"last_execution_manifest": manifest}),
        append_turn=AsyncMock(),
        save_context=AsyncMock(),
        record_llm_usage=AsyncMock(),
    )


# Set up the test scenario for manifest.
def _manifest() -> dict:
    return {
        "schema_version": 2,
        "total_calls": 5,
        "tools": [
            {
                "name": "consult_model",
                "call_count": 1,
                "evidence_ids": ["E5"],
                "sources": ["delegation"],
                "statuses": ["ok"],
                "fresh_at_completion": True,
            },
            {
                "name": "get_host_context",
                "call_count": 1,
                "evidence_ids": ["E1"],
                "sources": ["checkmk"],
                "statuses": ["ok"],
                "fresh_at_completion": True,
            },
        ],
        "evidence_ids": ["E1", "E2", "E3", "E4", "E5"],
        "sources": ["checkmk", "delegation"],
        "delegation": {
            "performed": True,
            "level": "E2",
            "profile": "test_e2",
            "enforced": True,
        },
        "route": {
            "path_id": "explicit_escalation",
            "decision_status": "selected",
        },
    }


# Regression case: provenance query detection is multilingual and bounded.
def test_provenance_query_detection_is_multilingual_and_bounded() -> None:
    assert is_execution_provenance_query(
        "Какие данные ты использовал и какие инструменты?"
    )
    assert is_execution_provenance_query("Действительно ли не вызывались tools?")
    assert is_execution_provenance_query("What tools did you call?")
    assert is_execution_provenance_query("באילו כלים השתמשת?")

    assert not is_execution_provenance_query("Какие инструменты тебе доступны?")
    assert not is_execution_provenance_query(
        "Проведи E2-анализ node3 по актуальным данным Check_MK."
    )


# Regression case: manifest is aggregated and contains no payload or request identity.
def test_manifest_is_aggregated_and_contains_no_payload_or_request_identity() -> None:
    manifest = build_execution_manifest(
        snapshot={
            "request_id": "secret-request-id",
            "user_text": "secret user text",
            "calls": [
                {
                    "name": "get_host_context",
                    "arguments": {"host": "secret-target"},
                    "evidence_id": "E1",
                },
                {
                    "name": "consult_model",
                    "arguments": {"task": "secret prompt"},
                    "evidence_id": "E2",
                },
            ],
            "entries": [
                {
                    "name": "get_host_context",
                    "evidence_id": "E1",
                    "source": "checkmk",
                    "status": "ok",
                    "fresh_until": 200.0,
                    "payload": "secret payload",
                    "payload_hash": "secret hash",
                    "target": "secret-target",
                },
                {
                    "name": "consult_model",
                    "evidence_id": "E2",
                    "source": "delegation",
                    "status": "ok",
                    "fresh_until": 200.0,
                },
            ],
        },
        route_decision={
            "path_id": "explicit_escalation",
            "decision_status": "selected",
        },
        messages=[],
        now=100.0,
    )

    assert manifest["total_calls"] == 2
    assert manifest["evidence_ids"] == ["E1", "E2"]
    assert manifest["delegation"]["performed"] is True
    serialized = json.dumps(manifest)
    for forbidden in (
        "secret-request-id",
        "secret user text",
        "secret-target",
        "secret prompt",
        "secret payload",
        "secret hash",
        "arguments",
        "payload_hash",
        "request_id",
    ):
        assert forbidden not in serialized


# Regression case: provenance answer is runtime backed and preserves previous manifest.
def test_provenance_answer_is_runtime_backed_and_preserves_previous_manifest() -> None:
    manifest = _manifest()
    sessions = _sessions(manifest)
    nlp_router = SimpleNamespace(
        detect_language=lambda _text: ("ru", 1.0),
        route=AsyncMock(
            return_value=RouteDecision(
                path_id="previous_execution_provenance",
                path_map_version="v1",
                destination="execution_provenance",
                decision_status="selected",
                reason="compiled_pattern_match",
                language="ru",
                language_confidence=1.0,
            )
        ),
    )
    service = AgentService(
        settings=AgentSettings(),
        models=_Models(),
        sessions=sessions,
        tools=[],
        nlp_router=nlp_router,
    )
    service._invoke = AsyncMock()

    answer = asyncio.run(
        service.respond(
            "thread-provenance",
            "Какие данные ты использовал и какие инструменты?",
            request_id="request-provenance",
        )
    )

    assert "Вызовов tools: **5**" in answer
    assert "`get_host_context`" in answer
    assert "`consult_model`" in answer
    assert "level=E2" in answer
    assert "Текущий мета-вопрос tools не запускал" in answer
    service._invoke.assert_not_awaited()
    saved = sessions.save_context.await_args.args[1]
    assert saved["last_execution_manifest"] == manifest


# Regression case: missing manifest is reported as unknown not as zero calls.
def test_missing_manifest_is_reported_as_unknown_not_as_zero_calls() -> None:
    answer = render_execution_manifest({}, "Какие tools ты вызывал?")

    assert "manifest отсутствует" in answer
    assert "утверждать" in answer
    assert "Инструменты не вызывались" not in answer
