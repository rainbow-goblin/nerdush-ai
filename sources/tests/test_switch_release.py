"""Switch regressions preserve endpoint identity, units and bounded delivery."""
from copy import deepcopy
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
    assert str(answer).count("status: up") == 1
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
