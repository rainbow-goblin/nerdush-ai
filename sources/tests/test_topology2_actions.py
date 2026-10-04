"""Existing deterministic routes validate against the actual current graph."""

import pytest
from nerdush.agent.presentation import parse_draft, render_answer
from nerdush.agent.topology2_actions import Topology2Actions
from test_topology2_query import (
    environment as environment,  # noqa: PLC0414 - pytest fixture export
)


@pytest.mark.parametrize(
    "action,slots",
    [
        ("monitoring_summary", {}),
        ("host_status", {"host": "alpha"}),
        ("compare_hosts", {"host_a": "alpha", "host_b": "beta"}),
        ("fleet_resources", {}),
        *[
            ("host_group_report", {"selector": selector})
            for selector in (
                "monitoring.host_state",
                "monitoring.service_state",
                "monitoring.problem_service",
                "monitoring.acknowledged",
                "monitoring.downtime",
            )
        ],
    ],
)
async def test_action_queries_use_declared_topology2_paths(environment, action, slots):
    service, repository, _, calls, _ = environment

    async def query(request):
        result = await service.query(request, scope="action", live_enabled=False)
        assert "error" not in result
        return result

    draft = await Topology2Actions(repository, query).execute(
        [{"action_id": action, "slots": slots}], language="ru"
    )
    assert draft.presentation.result_refs
    assert render_answer(draft, service, scope="action")
    assert not calls  # Disabled Live never activates an old fallback collector.


def test_renderer_owns_layout_and_code_fences():
    with pytest.raises(ValueError):
        parse_draft('{"content":{"paragraphs":["**model formatting**"]}}')
    draft = parse_draft(
        '{"content":{"paragraphs":["print(42)"]},"presentation":{"kind":"code","language":"python"}}'
    )
    assert render_answer(draft, None, scope="none") == "```python\nprint(42)\n```"


async def test_monitoring_summary_uses_one_plan_and_renders_sql_summary(environment):
    service, repository, _, calls, _ = environment
    plans = []

    async def query(request):
        plans.append(request)
        return await service.query(request, scope="action")

    draft = await Topology2Actions(repository, query).execute(
        [{"action_id": "monitoring_summary"}], language="ru"
    )
    assert len(plans) == 1
    assert len(calls) == 2  # One host batch and one contributing service batch.
    rendered = render_answer(draft, service, scope="action")
    assert "hosts" in rendered and "present" in rendered and "4" in rendered
