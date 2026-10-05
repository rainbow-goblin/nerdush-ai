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


async def test_grouped_hardware_sql_preserves_unknown_capacity_and_separates_optical(environment):
    from nerdush.agent.presentation import AnswerContent, AnswerDraft, Presentation
    from nerdush.topology2.records import Disk

    service, repository, _, calls, _ = environment
    host = next(iter(repository.snapshot.hosts.values()))
    host.hardware.disks = {
        "nvme0": Disk(model="WD Blue", size_bytes=1000204886016, type="nvme"),
        "nvme1": Disk(model="WD Blue", size_bytes=1000204886016, type="nvme"),
        "sr0": Disk(model="Virtual CDROM0", size_bytes=1073741312),
        "unknown": Disk(model="Unreported capacity"),
    }
    result = await service.query({"sql": """
        WITH groups AS (
          SELECT host_ref,model,size_bytes,count(*) AS quantity FROM disk
          WHERE type IS DISTINCT FROM 'optical'
            AND NOT regexp_matches(coalesce(model,''),'(?i)(CD[- ]?ROM|DVD[- ]?ROM)')
          GROUP BY host_ref,model,size_bytes
        ), grouped AS (
          SELECT host_ref,list(struct_pack(model:=model,quantity:=quantity,
            capacity:=printf('%.2f GB',size_bytes/1000000000.0)) ORDER BY model,size_bytes) AS disks
          FROM groups GROUP BY host_ref
        ) SELECT h.name,g.disks FROM hosts h LEFT JOIN grouped g ON g.host_ref=h.ref ORDER BY h.name
        """}, scope="hardware", live_enabled=False)
    assert "error" not in result
    rows = service.result(result["result_ref"], scope="hardware")["rows"]
    assert rows[0]["disks"] == [
        {"model": "Unreported capacity", "quantity": 1, "capacity": None},
        {"model": "WD Blue", "quantity": 2, "capacity": "1000.20 GB"},
    ]
    draft = AnswerDraft(content=AnswerContent(), presentation=Presentation(
        kind="table", result_refs=[result["result_ref"]]))
    answer = render_answer(draft, service, scope="hardware")
    assert "Virtual CDROM" not in answer and "WD Blue" in answer
    assert "quantity: 2" in answer and '"model"' not in answer and "graph/" not in answer
    assert not calls
