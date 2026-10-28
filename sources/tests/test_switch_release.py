"""Switch regressions preserve endpoint identity, units and bounded delivery."""
from copy import deepcopy
from dataclasses import replace
import pytest

from nerdush.presentation.answer import render_answer
from nerdush.telegram.paging import PendingReply
from nerdush.topology2.classification import reconcile_host
from nerdush.topology2.records import Interface, LldpNeighbor, Port
from test_cypher import evaluate, service as service
from test_topology2_query import environment as environment
from test_infrastructure_engine import settings as settings


def render(settings, payload, presentation, facts=()):
    """Replay retained selections through the configured production renderer."""
    class Results:
        def result(self, reference, *, scope):
            return payload
    draft = settings.agent.interface_standard.answer_model.model_validate({
        "content": {"facts": list(facts)},
        "presentation": {"kind": "table", "result_refs": ["saved"], **presentation}})
    answer = render_answer(draft, Results(), scope="turn", settings=settings.agent.e0.presentation,
                           declaration=settings.agent.e0_declaration)
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=64,
        formats=settings.telegram.message_formats, delivery_policy=settings.telegram.delivery)
    return answer, pending


def test_aggregates_keep_quantities_without_inheriting_host_identity(environment, settings):
    host = next(iter(environment[2].hosts.values()))
    host.hardware.ports = {"a": Port(name="a", speed_mbps=1000), "b": Port(name="b", speed_mbps=10000)}
    result = evaluate(environment, "MATCH (h:Host)-[:HAS_PORT]->(p:Port) WHERE h.name='alpha' "
        "RETURN count(DISTINCT p) AS ports,collect(DISTINCT p.speed_mbps) AS speeds")
    assert result["rows"] == [{"ports": 2, "speeds": [1000, 10000]}]
    assert result["column_semantics"]["ports"].get("kind") != "Host"
    assert result["column_semantics"]["speeds"]["unit"] == "mbit_per_second"
    answer, pending = render(settings, result, {"columns": [{"key": "ports", "label": "Count"},
                                                          {"key": "speeds", "label": "Speed"}]})
    assert "1G<br>10G" in answer
    assert all(unit.shared_host is None for unit in pending.units)


def test_empty_optional_collect_is_known_but_missing_record_field_is_unknown(environment):
    host = next(iter(environment[2].hosts.values()))
    host.hardware.ports = {"a": Port(name="a")}
    result = evaluate(environment, "MATCH (h:Host)-[:HAS_PORT]->(p:Port) WHERE h.name='alpha' "
        "OPTIONAL MATCH (p)-[:LLDP]->(q:Port) RETURN p.name AS port,collect(q.name) AS neighbors")
    assert result["rows"] == [{"port": "a", "neighbors": []}]
    assert result["query_complete"] is True
    unknown = evaluate(environment, "MATCH (h:Host)-[:HAS_PORT]->(p:Port) WHERE h.name='alpha' "
        "RETURN collect(p.model) AS models")
    assert unknown["coverage"]["aggregate_operands"] == {"models": {"unknown": 1}}


def test_lldp_diagnostics_respect_the_requested_remote_owner(environment):
    first, second, third = environment[2].hosts.values()
    first.hardware.ports = {
        "a": Port(name="a", lldp_neighbors=[LldpNeighbor(system="beta", port="missing")]),
        "b": Port(name="b", lldp_neighbors=[LldpNeighbor(system="gamma", port="c")])}
    second.hardware.ports = {"x": Port(name="x")}
    third.hardware.ports = {"c": Port(name="c")}
    query = ("MATCH (h:Host)-[:HAS_PORT]->(p:Port)-[:LLDP]->(q:Port)<-[:HAS_PORT]-(peer:Host) "
             "WHERE h.name='alpha' AND peer.name=$peer RETURN p.name AS port,q.name AS remote")
    good = evaluate(environment, query, {"peer": "gamma"})
    assert good["rows"] == [{"port": "b", "remote": "c"}]
    assert good["query_complete"] and not good["issues"]
    gap = evaluate(environment, query, {"peer": "beta"})
    assert not gap["rows"] and not gap["query_complete"]


def test_junos_numeric_peer_requires_parent_mapping_and_reciprocal_evidence(environment):
    first, second, _ = environment[2].hosts.values()
    for host, name, index, unit_index, peer, remote in (
        (first, "xe-0/0/0", 512, 544, "beta", "582"),
        (second, "xe-0/0/3", 513, 582, "alpha", "512")):
        host.platform = "junos"
        host.hardware.ports = {name: Port(name=name, kind="physical", snmp_type=6, snmp_index=index,
            lldp_neighbors=[LldpNeighbor(system=peer, port=remote)])}
        host.network.interfaces = {
            name: Interface(name=name, kind="physical", snmp_type=6, snmp_index=index),
            name + ".0": Interface(name=name + ".0", snmp_type=53, snmp_index=unit_index)}
    query = ("MATCH (h:Host)-[:HAS_PORT]->(p:Port)-[:LLDP]->(q:Port) "
             "WHERE h.name='alpha' RETURN p.name AS port,q.name AS peer")
    assert evaluate(environment, query)["rows"] == []
    for host in (first, second):
        reconcile_host(environment[2], host.asset, environment[1].reader.catalogue.declaration)
        unit = host.network.interfaces[next(key for key in host.network.interfaces if key.endswith('.0'))]
        assert unit.kind == "subinterface" and unit.parent in host.hardware.ports
    assert evaluate(environment, query)["rows"] == [{"port": "xe-0/0/0", "peer": "xe-0/0/3"}]
    second.hardware.ports["duplicate"] = deepcopy(second.hardware.ports["xe-0/0/3"])
    assert evaluate(environment, query)["rows"] == []
    del second.hardware.ports["duplicate"]
    second.hardware.ports["xe-0/0/3"].lldp_neighbors.clear()
    assert evaluate(environment, query)["rows"] == []


def test_repeated_observations_preserve_paired_endpoints_once_per_port(environment):
    first, second, _ = environment[2].hosts.values()
    first.hardware.ports = {"a": Port(name="a", lldp_neighbors=[LldpNeighbor(system="beta", port="b"),
                                                              LldpNeighbor(system="beta", port="b")])}
    second.hardware.ports = {"b": Port(name="b")}
    result = evaluate(environment, "MATCH (h:Host)-[:HAS_PORT]->(p:Port) WHERE h.name='alpha' "
        "OPTIONAL MATCH (p)-[:LLDP]->(q:Port)<-[:HAS_PORT]-(peer:Host) "
        "RETURN p.key AS key,p.name AS port,collect(DISTINCT CASE WHEN peer IS NULL THEN null "
        "ELSE {host:peer.name,port:q.name} END) AS neighbors")
    assert result["rows"] == [{"key": "a", "port": "a", "neighbors": [{"host": "beta", "port": "b"}]}]


def test_documented_switch_projection_preserves_same_name_remote_port_identities(environment):
    from pathlib import Path
    import yaml
    first, second, _ = environment[2].hosts.values()
    first.hardware.ports = {"a": Port(name="a", kind="physical", oper_status="up", lldp_neighbors=[
        LldpNeighbor(system="beta", port="b1"), LldpNeighbor(system="beta", port="b2")])}
    second.hardware.ports = {"b1": Port(name="same"), "b2": Port(name="same")}
    guide = yaml.safe_load((Path(__file__).parents[1] / 'YAML/prompts/e0_contract.yml').read_text())
    query = next(line.split(': ', 1)[1] for line in guide['query_guides']['switch_inventory'].splitlines()
                 if line.startswith('Example active switch ports:'))
    result = evaluate(environment, query, {'host': 'alpha'})
    assert len(result['rows']) == 1
    peers = result['rows'][0]['neighbors']
    assert len(peers) == 2 and {peer['port_key'] for peer in peers} == {'b1', 'b2'}
    assert {peer['port'] for peer in peers} == {'same'}


def test_aggregated_peer_pairs_do_not_multiply_the_selected_port(settings):
    payload = {"rows": [{"port": "a", "neighbors": [{"host": "beta", "port": "b"},
                                                       {"host": "gamma", "port": "c"}]}],
               "column_semantics": {"neighbors": {"derived": True, "collection_kind": "RetainedPeer"}},
               "query_complete": True}
    answer, pending = render(settings, payload, {})
    assert answer.tables[0].rows == pending.total == 1
    assert "beta" in answer and "gamma" in answer and "port: b" in answer and "port: c" in answer


@pytest.mark.asyncio
async def test_saved_peer_map_aggregate_keeps_pairs_without_transport_indices(service, environment, settings):
    first, second, third = environment[2].hosts.values()
    first.hardware.ports = {"a": Port(name="a", lldp_neighbors=[LldpNeighbor(system="beta", port="b"),
                                                              LldpNeighbor(system="gamma", port="c")])}
    second.hardware.ports = {"b": Port(name="b")}
    third.hardware.ports = {"c": Port(name="c")}
    source = await service.query("MATCH (h:Host)-[:HAS_PORT]->(p:Port)-[:LLDP]->(q:Port)<-[:HAS_PORT]-(peer:Host) "
        "WHERE h.name='alpha' RETURN p.name AS port,collect(DISTINCT {host:peer.name,port:q.name}) AS neighbors", scope="turn")
    selected = await service.query("CALL topology.result($ref) YIELD row RETURN row.port AS port,row.neighbors AS neighbors",
                                   parameters={"ref": source["result_ref"]}, scope="turn")
    result = service.result(selected["result_ref"], scope="turn")
    answer, pending = render(settings, result, {})
    assert answer.tables[0].rows == pending.total == 1
    assert "beta" in answer and "gamma" in answer and "port: b" in answer and "port: c" in answer
    assert "key:" not in answer


def test_switch_details_and_scalar_facts_do_not_consume_a_message_each(settings):
    payload = {"rows": [{"port": "a", "neighbor": "beta", "status": "up"},
                        {"port": "b", "neighbor": "beta", "status": "up"}], "query_complete": True,
               "column_semantics": {"neighbor": {"kind": "Host", "field": "name"}}}
    facts = [{"key": "rows.0.port", "label": f"Fact {i}", "result_ref": "saved"} for i in range(6)]
    answer, pending = render(settings, payload, {"columns": [{"key": "port", "label": "Port"},
        {"key": "neighbor", "label": "Host"}], "preserve_columns": True,
        "result_titles": {"saved": "Switch ports"}}, facts)
    assert all(unit.shared_host is None for unit in pending.units if unit.row is not None)
    assert answer.tables[0].detail_headers == ()
    assert "status: up" not in answer  # Unselected fields stay retained, not implicit Details.
    assert payload['rows'][0]['status'] == 'up'
    assert len([unit for unit in pending.units if unit.row is None]) == 1
    assert all("Switch ports" not in unit.text for unit in pending.units if unit.row is None)


def test_nested_lldp_keeps_selected_columns_without_inferred_peer_fields(settings):
    observation = {"label": "LldpNeighbor", "key": 0, "properties": {
        "reported_system": "beta", "port": "582", "management_address": "192.0.2.2",
        "source_row": 12, "local_port_id_subtype": None, "chassis_id": "00:11:22:33:44:55"}}
    payload = {"rows": [{"local_port": "a", "observations": [observation]}], "query_complete": True}
    original = deepcopy(payload)
    answer, _ = render(settings, payload, {})
    # Child fields are selected explicitly in the query; a transport record
    # label must not replace the parent projection or imply resolved ports.
    assert answer.tables[0].headers == ("local port", "observations")
    assert answer.tables[0].rows == 1
    assert "beta" in answer and "582" in answer
    assert payload == original
    assert "label:" not in answer and "properties:" not in answer and "key: 0" not in answer


def nic_switch_pair(environment):
    """Model a NIC advertising its product name, and an indexed Junos unit."""
    first, second, third = environment[2].hosts.values()
    first.hardware.ports = {"ens0": Port(name="ens0", kind="physical", mac="b0:26:28:f2:18:76",
        lldp_neighbors=[LldpNeighbor(system="beta", port="519")])}
    first.network.interfaces = {"ens0": Interface(name="ens0", kind="physical", mac="b0:26:28:f2:18:76")}
    second.platform = "junos"
    second.hardware.ports = {"xe-0/1/5": Port(name="xe-0/1/5", kind="physical", snmp_index=512,
        description="Compute VLANs", lldp_neighbors=[LldpNeighbor(system="Broadcom 57416", port="b0:26:28:f2:18:76")])}
    second.network.interfaces = {
        "xe-0/1/5": Interface(name="xe-0/1/5", kind="physical", snmp_index=512),
        "xe-0/1/5.0": Interface(name="xe-0/1/5.0", kind="subinterface", parent="xe-0/1/5", snmp_index=519)}
    return first, second, third


NIC_SWITCH_QUERY = ("MATCH (h:Host)-[:HAS_PORT]->(p:Port)-[:LLDP]->(q:Port)<-[:HAS_PORT]-(peer:Host) "
    "WHERE h.name='alpha' RETURN h.name AS host,p.name AS interface,peer.name AS switch,"
    "q.name AS switch_port,q.description AS description")


@pytest.mark.parametrize("indexed", [False, True])
def test_nic_product_name_resolves_by_unique_reciprocal_mac(environment, indexed):
    from nerdush.topology2.merge import reindex
    first, second, _ = nic_switch_pair(environment)
    if indexed:
        reindex(environment[2])
    assert evaluate(environment, NIC_SWITCH_QUERY)["rows"] == [{"host": "alpha", "interface": "ens0",
        "switch": "beta", "switch_port": "xe-0/1/5", "description": "Compute VLANs"}]
    assert second.hardware.ports["xe-0/1/5"].lldp_neighbors[0].system == "Broadcom 57416"
    # The reverse direction also resolves the NIC's MAC without inventing a host name.
    result = evaluate(environment, "MATCH (h:Host)-[:HAS_PORT]->(p:Port)-[:LLDP]->(q:Port) "
        "WHERE h.name='beta' RETURN q.name AS port")
    assert result["rows"] == [{"port": "ens0"}]


@pytest.mark.parametrize("defect", ["duplicate_host_mac", "duplicate_port_mac", "conflicting_name",
    "conflicting_address", "conflicting_chassis", "missing_parent", "duplicate_index", "missing_reverse",
    "wrong_reverse_port", "case_duplicate_name"])
def test_nic_reciprocal_evidence_keeps_ambiguity_and_conflicts_unresolved(environment, defect):
    from nerdush.topology2.merge import reindex
    first, second, third = nic_switch_pair(environment)
    reverse = second.hardware.ports["xe-0/1/5"].lldp_neighbors[0]
    if defect == "case_duplicate_name":
        third.aliases = ["BETA"]
    elif defect == "duplicate_host_mac":
        third.hardware.ports = {"eth0": Port(name="eth0", mac=first.hardware.ports['ens0'].mac)}
    elif defect == "duplicate_port_mac":
        first.hardware.ports["other"] = Port(name="other", mac=first.hardware.ports['ens0'].mac)
    elif defect == "conflicting_name":
        reverse = replace(reverse, system=third.name)
    elif defect == "conflicting_address":
        third.checkmk_address = "192.0.2.3"
        reverse = replace(reverse, management_address=third.checkmk_address)
    elif defect == "conflicting_chassis":
        third.hardware.ports = {"eth0": Port(name="eth0", mac="02:00:00:00:00:03")}
        reverse = replace(reverse, chassis_id=third.hardware.ports['eth0'].mac)
    elif defect == "missing_parent":
        second.network.interfaces['xe-0/1/5.0'] = replace(second.network.interfaces['xe-0/1/5.0'], parent=None)
    elif defect == "duplicate_index":
        second.hardware.ports['other'] = Port(name="other", snmp_index=519, lldp_neighbors=[deepcopy(reverse)])
    elif defect == "missing_reverse":
        second.hardware.ports['xe-0/1/5'].lldp_neighbors.clear()
    elif defect == "wrong_reverse_port":
        reverse = replace(reverse, port="02:00:00:00:00:77")
    if defect not in {"missing_reverse", "duplicate_index"}:
        second.hardware.ports["xe-0/1/5"].lldp_neighbors[:] = [reverse]
    reindex(environment[2])
    result = evaluate(environment, NIC_SWITCH_QUERY)
    assert result['rows'] == []
    assert not result['query_complete']


@pytest.mark.parametrize("parent", ["ens0", None, "missing", "cycle"])
def test_shared_interface_mac_requires_an_explicit_unique_physical_parent(environment, parent):
    first, second, _ = nic_switch_pair(environment)
    first.network.interfaces['ens0.10'] = Interface(name='ens0.10', kind='subinterface', parent=parent,
        mac=first.network.interfaces['ens0'].mac)
    if parent == 'cycle':
        first.network.interfaces['ens0'] = replace(first.network.interfaces['ens0'], parent='ens0.10')
        first.network.interfaces['ens0.10'] = replace(first.network.interfaces['ens0.10'], parent='ens0')
    second.network.interfaces['xe-0/1/5'] = replace(second.network.interfaces['xe-0/1/5'],
        lldp_neighbors=deepcopy(second.hardware.ports['xe-0/1/5'].lldp_neighbors))
    result = evaluate(environment, "MATCH (h:Host)-[:HAS_INTERFACE]->(p:Interface)-[:LLDP]->(q:Interface) "
        "WHERE h.name='beta' RETURN q.name AS port")
    assert result['rows'] == ([{'port': 'ens0'}] if parent == 'ens0' else [])


@pytest.mark.asyncio
async def test_followup_can_replace_unsuitable_device_selection_with_port_evidence(service, environment, settings):
    """Replay data/query/render steps; semantic model acceptance is a separate live test."""
    from nerdush.topology2.collectors import host_lldp
    from nerdush.topology2.records import from_mapping
    first, _, _ = nic_switch_pair(environment)
    fragment = host_lldp(None, {}, '', interfaces={'ens0': {'name': 'ens0'}}, rows=[{
        'local_port': 'ens0', 'neighbor_name': 'beta', 'neighbor_port': '519',
        'port_description': 'Compute VLANs', 'system_description': 'Juniper JUNOS device'}])
    neighbor = from_mapping(LldpNeighbor, fragment.value['interfaces']['ens0']['lldp_neighbors'][0])
    first.hardware.ports['ens0'] = replace(first.hardware.ports['ens0'], lldp_neighbors=[neighbor])
    old = await service.query("MATCH (h:Host)-[:HAS_PORT]->(p:Port) WHERE h.name='alpha' "
        "UNWIND p.lldp_neighbors AS n RETURN n.system_description AS switch_description", scope='turn')
    retained = service.result(old['result_ref'], scope='turn')
    assert retained['column_semantics']['switch_description']['field'] == 'system_description'
    new = await service.query(NIC_SWITCH_QUERY, scope='turn')
    selected = service.result(new['result_ref'], scope='turn')
    assert selected['rows'][0]['switch_port'] == 'xe-0/1/5'
    assert selected['rows'][0]['description'] == 'Compute VLANs'
    answer, _ = render(settings, selected, {'columns': [
        {'key': 'interface', 'label': 'Interface'}, {'key': 'switch', 'label': 'Switch'},
        {'key': 'switch_port', 'label': 'Port'}, {'key': 'description', 'label': 'Port description'}],
        'preserve_columns': True})
    assert 'Compute VLANs' in answer and 'xe-0/1/5' in answer
    assert 'Juniper JUNOS device' not in answer
    assert service.result(old['result_ref'], scope='turn')['rows'] == [{'switch_description': 'Juniper JUNOS device'}]
