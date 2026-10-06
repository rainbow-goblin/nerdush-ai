"""Compiled action IDs preserve source separation and retained presentation."""
import pytest
from test_topology2_query import environment as environment  # noqa: PLC0414

from nerdush.agent.presentation import render_answer
from nerdush.agent.topology2_actions import Topology2Actions, monitoring_query


@pytest.mark.parametrize("action,slots", [
    ("monitoring_summary", {}), ("host_status", {"host": "alpha"}),
    ("compare_hosts", {"host_a": "alpha", "host_b": "beta"}), ("fleet_resources", {}),
    *[("host_group_report", {"selector": selector}) for selector in
      ("monitoring.host_state", "monitoring.service_state", "monitoring.problem_service", "monitoring.acknowledged", "monitoring.downtime")],
])
async def test_actions_use_direct_topology_and_current_socket_tools(environment, action, slots):
    service, repository, *_ = environment
    seen = []
    async def query(request):
        assert "sql" not in request
        seen.append(("static", request))
        return await service.query(request, scope="action")
    async def live(text):
        assert text.startswith("GET ")
        seen.append(("live", text))
        return service.retain_report({"rows": [{"host": "alpha", "state": "OK", "output": "current"}],
            "query_complete": True, "source": "livestatus", "query_language": "lql"}, scope="action")
    async def problems(**arguments):
        seen.append(("problems", arguments))
        return service.retain_report({"rows": [], "counts": {"services": 0, "hosts": 0},
            "query_complete": True, "source": "livestatus"}, scope="action")
    draft = await Topology2Actions(repository, query, live=live, problems=problems).execute(
        [{"action_id": action, "slots": slots}], language="ru")
    assert draft.presentation.result_refs
    assert render_answer(draft, service, scope="action")
    if action == "host_status":
        assert [source for source, _ in seen] == ["live"]
    if action == "compare_hosts":
        assert [source for source, _ in seen] == ["static", "live"]
    if action == "fleet_resources":
        assert [source for source, _ in seen] == ["static"]
    if action == "monitoring_summary":
        assert [source for source, _ in seen] == ["problems"]


async def test_disabled_live_status_reports_gap_without_inventory(environment):
    service, repository, *_ = environment
    draft = await Topology2Actions(repository, lambda request: service.query(request, scope="action")).execute(
        [{"action_id": "host_status", "slots": {"host": "alpha"}}], language="en")
    assert not draft.presentation.result_refs
    assert "disabled" in " ".join(draft.content.caveats)
    assert "alpha" in render_answer(draft, service, scope="action")


def test_monitoring_group_filter_uses_core_predicate_and_all_named_hosts():
    text = monitoring_query(names=["alpha", "beta"], selector="monitoring.acknowledged")
    assert "GET services" in text and "Filter: acknowledged = 1" in text
    assert "Filter: host_name = alpha\nFilter: host_name = beta\nOr: 2" in text
    assert "Limit:" not in text


async def test_ambiguous_host_never_selects_first_candidate(environment):
    _, repository, *_ = environment
    draft = await Topology2Actions(repository, None).execute(
        [{"action_id": "host_status", "slots": {"host": "shared"}}], language="ru")
    assert "неоднозначен" in " ".join(draft.content.caveats) and not draft.presentation.result_refs
