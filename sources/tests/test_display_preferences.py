"""Provisional presentation defaults preserve the retained source and explicit views."""
from copy import deepcopy

import pytest

from nerdush.presentation.answer import render_answer
from nerdush.telegram.paging import PendingReply
from nerdush.topology2.records import Cpu
from test_agent_service import runtime as runtime  # noqa: PLC0414


@pytest.mark.asyncio
async def test_documented_network_query_from_raw_facts_to_retained_table(runtime):
    """Execute the model-visible example against real source normalization and rendering."""
    import yaml
    from pathlib import Path
    from types import SimpleNamespace
    from nerdush.topology2.build import build
    from nerdush.topology2.catalogue import default_catalogue
    from nerdush.topology2.enrichment import EnrichmentPass
    from nerdush.topology2.enrichment_collectors import load_standard
    from nerdush.topology2.repository import ResidentGraph
    from nerdush.topology2.sources import RawData

    agent, _, _, graph = runtime
    root = Path(__file__).parents[1]
    declaration = default_catalogue().declaration
    standard = load_standard(str(root / 'YAML/enrichment.yml'), declaration)
    observed = '2026-10-01T00:00:00+00:00'
    payload = {'ansible_system': 'Linux', 'ansible_product_uuid': '84cbee16-2df4-4379-9aa7-a949b150c4e7',
               'ansible_interfaces': ['eth0', 'eth1', 'eth0_0', 'lo', 'tap0'],
               'ansible_eth0': {'device': 'eth0', 'pciid': '0000:01:00.0', 'module': 'virtio_net',
                    'mtu': 9000, 'speed': 10000, 'macaddress': '02:00:00:00:00:01',
                    'ipv4': {'address': '192.0.2.1', 'prefix': '24'},
                    'ipv4_secondaries': [{'address': '192.0.2.2', 'prefix': '24'}],
                    'ipv6': [{'address': '2001:db8::1', 'prefix': '64'}]},
               'ansible_eth1': {'device': 'eth1', 'pciid': '0000:02:00.0', 'module': 'virtio_net',
                    'mtu': 1500, 'speed': 0, 'macaddress': '02:00:00:00:00:02'},
               'ansible_eth0_0': {'ipv4_secondaries': [{'address': '192.0.2.2', 'prefix': '24'}]},
               'ansible_lo': {'device': 'lo', 'ipv4': {'address': '127.0.0.1', 'prefix': '8'}},
               'ansible_tap0': {'device': 'tap0', 'ipv4': {'address': '198.51.100.1', 'prefix': '24'}}}
    enrichment = EnrichmentPass(standard, SimpleNamespace(source_priority=['ansible_facts']))
    enrichment.add('guest', 'ansible_facts', payload, declaration, observed)
    snapshot = build(RawData(hosts={'guest': {'name': 'guest', 'labels': {'cmk/os_family': 'linux'}}}), enrichment=enrichment)
    snapshot.source_failures['dns'] = 'unrelated enrichment timeout'
    graph.repository._resident = ResidentGraph(snapshot, 'network-fixture', 'publication-time')
    guide = yaml.safe_load((root / 'YAML/prompts/e0_contract.yml').read_text())['query_guides']
    guide = '\n'.join(guide.values())
    query = next(line.split(': ', 1)[1] for line in guide.splitlines() if line.startswith('Example physical adapter selection:'))
    graph.begin_scope('network-source')
    result = await agent.infrastructure_service.query(query, parameters={'host': 'guest'}, scope='network-source')
    saved = graph.result(result['result_ref'], scope='network-source')
    # The one unreported speed makes field coverage partial, while the unrelated
    # DNS failure does not affect the selected network objects or predicates.
    assert saved['query_complete'] is False
    assert saved['coverage']['objects'] == 'complete'
    assert saved['coverage']['predicates'] == 'complete'
    assert saved['coverage']['missing_fields'] == ['speed_mbps']
    assert saved['issues'] == []
    assert saved['rows'] == [
        {'host': 'guest', 'interface_key': 'eth0', 'interface': 'eth0',
         'ip_cidr': [{'ip': '192.0.2.1', 'prefix': 24}, {'ip': '192.0.2.2', 'prefix': 24}],
         'speed_mbps': 10000, 'mac': '02:00:00:00:00:01', 'mtu': 9000, 'driver': 'virtio_net'},
        {'host': 'guest', 'interface_key': 'eth1', 'interface': 'eth1', 'ip_cidr': [],
         'speed_mbps': None, 'mac': '02:00:00:00:00:02', 'mtu': 1500, 'driver': 'virtio_net'}]
    columns = [{'key': key, 'label': key} for key in ('interface', 'ip_cidr', 'speed_mbps', 'mac', 'mtu', 'driver')]
    # SQL retains the structured observations. CIDR is an explicit display format.
    columns[1]['format'] = 'ipv4_cidr'
    draft = agent.standard.answer_model.model_validate({'presentation': {
        'kind': 'table', 'result_refs': [result['result_ref']], 'columns': columns}})
    answer = render_answer(draft, graph, scope='network-source', settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language='en')
    assert answer.tables[0].rows == 2
    assert '192.0.2.2/24' in answer and '9000' in answer and 'virtio_net' in answer
    assert '0b/s' not in answer and 'interface key' not in answer.lower()
    followup = await agent.infrastructure_service.query(
        'CALL topology.result($ref) YIELD row RETURN row.interface AS interface,row.ip_cidr AS addresses,row.mtu AS mtu,row.driver AS driver ORDER BY interface',
        parameters={'ref': result['result_ref']}, scope='network-source')
    assert followup['generation'] == 'network-fixture' and followup['source_attempts'] == ['resident']
    assert graph.result(followup['result_ref'], scope='network-source')['rows'][1]['addresses'] == []
    assert graph.result(result['result_ref'], scope='network-source') == saved


@pytest.mark.asyncio
async def test_documented_network_join_preserves_duplicate_source_labels(runtime):
    """An executable prompt example must not multiply same-name source observations."""
    import yaml
    from pathlib import Path
    from nerdush.topology2.repository import ResidentGraph
    from test_topology2_preservation import snapshot, tree

    agent, _, _, graph = runtime
    generation, _ = snapshot(tree(interfaces=[
        {'description': 'eno1', 'index': index, 'phys_address': '02:00:00:00:00:01'} for index in (1, 2)]))
    graph.repository._resident = ResidentGraph(generation, 'duplicate-names', 'publication-time')
    guide = yaml.safe_load((Path(__file__).parents[1] / 'YAML/prompts/e0_contract.yml').read_text())['query_guides']
    guide = '\n'.join(guide.values())
    query = next(line.split(': ', 1)[1] for line in guide.splitlines() if line.startswith('Example physical adapter selection:'))
    graph.begin_scope('network-duplicates')
    result = await agent.infrastructure_service.query(query, parameters={'host': 'node'}, scope='network-duplicates')
    rows = graph.result(result['result_ref'], scope='network-duplicates')['rows']
    assert len(rows) == 2 and {row['interface_key'] for row in rows} == {'eno1/if1', 'eno1/if2'}
    assert all(row['interface'] == 'eno1' for row in rows)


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
    # The active YAML keeps MAC and MTU primary in the compact view.
    assert answer.tables[0].compact_columns == (0, 1, 2, 3, 4)
    for width, expected in ((64, (0, 1, 2, 3, 4)), (160, tuple(range(6)))):
        pending = PendingReply.parse(answer, chunk_size=3900, page_rows=10, width_chars=width,
                                     formats=agent.settings.e0.presentation.message_formats)
        unit = next(unit for unit in pending.units if unit.row is not None)
        assert unit.compact_columns == expected
        rendered = "\n".join(page.text for page in pending.pages(10))
        assert "192.168.55.250/22" in rendered
        assert "9000" in rendered
        if width == 64:
            assert "d8:5e:d3:44:ae:8c" in rendered and "ixgbe" not in rendered
        else:
            assert "d8:5e:d3:44:ae:8c" in rendered and "ixgbe" in rendered
    assert graph.result(result["result_ref"], scope="network-display") == original


@pytest.mark.asyncio
async def test_mtu_stays_in_primary_table_as_integer_when_model_marks_it_supplementary(runtime):
    """The reported 1500-byte MTU cannot become a tiny GiB capacity in Details."""
    agent, _, _, graph = runtime
    graph.begin_scope('mtu-display')
    rows = [dict(interface='em1', ip_cidr=[], speed_mbps=1000, mac='80:18:44:e3:9e:54', mtu=1500,
                 driver='igb', memory_bytes=1024**3)]
    result = graph.retain_report({'rows': rows, 'columns': list(rows[0]), 'query_complete': True},
                                 scope='mtu-display')
    reference = result['result_ref']
    columns = [{'key': key, 'label': label, 'compact': compact, **extra} for key, label, compact, extra in (
        ('interface', 'Interface', True, {}), ('ip_cidr', 'IPv4/CIDR', True, {}),
        ('speed_mbps', 'Speed', True, {'unit': 'mbit_per_second', 'display_unit': 'compact_rate'}),
        ('mac', 'MAC', False, {}),
        ('mtu', 'MTU', False, {'unit': 'bytes', 'display_unit': 'GiB'}),
        ('driver', 'Driver', False, {}),
        ('memory_bytes', 'Memory', False, {'unit': 'bytes', 'display_unit': 'GiB'}))]
    draft = agent.standard.answer_model.model_validate({'presentation': {
        'kind': 'table', 'result_refs': [reference], 'result_columns': {reference: columns}}})
    answer = render_answer(draft, graph, scope='mtu-display', settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration, language='en')
    assert '1500' in answer and '1 GiB' in answer
    assert '0.0000013969838619232177734375 GiB' not in answer
    pending = PendingReply.parse(answer, chunk_size=3900, page_rows=10, width_chars=64,
                                 formats=agent.settings.e0.presentation.message_formats)
    unit = next(unit for unit in pending.units if unit.row is not None)
    mtu_index = unit.headers.index('MTU')
    assert mtu_index in unit.view_columns
    assert unit.row[mtu_index] == '1500'
    assert 'MTU' not in pending.extra_data(unit)[0]
