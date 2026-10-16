"""Provisional presentation defaults preserve the retained source and explicit views."""
from copy import deepcopy

import pytest

from nerdush.presentation.answer import render_answer
from nerdush.telegram.paging import PendingReply
from nerdush.topology2.records import Cpu
from test_agent_service import runtime as runtime  # noqa: PLC0414


@pytest.mark.asyncio
async def test_cpu_record_overview_is_model_and_reported_logical_cpus_only(runtime):
    agent, _, _, graph = runtime
    host = next(iter(agent.topology2.snapshot.hosts.values()))
    host.hardware.cpu = Cpu(model="CPU model", sockets=2, cores_per_socket=8, threads_per_core=2, vcpus=32)
    graph.begin_scope("cpu-display")
    result = await agent.infrastructure_service.query(
        "MATCH (h:Host) RETURN h.name AS host,h.hardware.cpu AS cpu ORDER BY host", scope="cpu-display")
    saved = graph.result(result["result_ref"], scope="cpu-display")
    original = deepcopy(saved)
    draft = agent.standard.answer_model.model_validate({"presentation": {
        "kind": "table", "result_refs": [result["result_ref"]]}})
    answer = render_answer(draft, graph, scope="cpu-display", settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language="en")
    assert answer.tables[0].headers == ("Host", "CPU model", "vCPU")
    assert "32" in answer and "CPU model" in answer
    assert saved == original and host.hardware.cpu.threads_per_core == 2


@pytest.mark.asyncio
async def test_declared_network_compact_columns_apply_only_when_full_table_is_too_wide(runtime):
    agent, _, _, graph = runtime
    graph.begin_scope("network-display")
    rows = [{"interface": "enp216s0f0", "ip_cidr": "192.168.55.250/22", "speed": "10 Gbit/s",
             "mac": "d8:5e:d3:44:ae:8c", "mtu": 9000, "driver": "ixgbe"}]
    result = graph.retain_report({"rows": rows, "columns": list(rows[0]),
                                 "query_complete": True}, scope="network-display")
    original = deepcopy(graph.result(result["result_ref"], scope="network-display"))
    columns = [{"key": key, "label": label, "compact": primary} for key, label, primary in (
        ("interface", "Interface", True), ("ip_cidr", "IP/CIDR", True), ("speed", "Speed", True),
        ("mac", "MAC", False), ("mtu", "MTU", False), ("driver", "Driver", False))]
    draft = agent.standard.answer_model.model_validate({"presentation": {
        "kind": "table", "preserve_columns": True, "result_refs": [result["result_ref"]], "columns": columns}})
    # The same declaration must survive the actual structured model transport.
    draft = agent.standard.decode_answer_transport(agent.standard.encode_answer_transport(draft.model_dump()))
    answer = render_answer(draft, graph, scope="network-display", settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language="en")
    assert answer.tables[0].compact_columns == (0, 1, 2)
    for width, expected in ((64, (0, 1, 2)), (160, tuple(range(6)))):
        pending = PendingReply.parse(answer, chunk_size=3900, page_rows=10, width_chars=width,
                                     formats=agent.settings.e0.presentation.message_formats)
        unit = next(unit for unit in pending.units if unit.row is not None)
        assert unit.compact_columns == expected
        rendered = "\n".join(page.text for page in pending.pages(10))
        assert "192.168.55.250/22" in rendered
        if width == 64:
            assert "d8:5e:d3:44:ae:8c" not in rendered and "ixgbe" not in rendered
        else:
            assert "d8:5e:d3:44:ae:8c" in rendered and "ixgbe" in rendered
    assert graph.result(result["result_ref"], scope="network-display") == original
