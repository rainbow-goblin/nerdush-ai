"""Cypher integration: typed paths, populations, full selections and source calls."""
from copy import deepcopy

import pytest

from nerdush.infrastructure_query.engine import InfrastructureQueryService
from nerdush.topology2.cypher_graph import GraphSchema, GraphView
from nerdush.topology2.cypher_parser import parse
from nerdush.topology2.cypher_runtime import Executor, Validator
from nerdush.topology2.query_common import QueryError, WorkBudget

from test_topology2_query import environment as environment
from test_infrastructure_engine import settings as settings


def evaluate(environment, text, parameters=None):
    graph, repository, _, _, _ = environment
    budget = WorkBudget(graph.limits)
    schema = GraphSchema(graph.schema)
    view = GraphView(repository.capture().snapshot, schema, budget)
    query = parse(text, graph.limits)
    Validator(schema, parameters or {}, {}).validate(query)
    executor = Executor(view, parameters)
    return executor.result(executor.run(query))


def test_measurement_metadata_survives_collect_map_slice_and_unwind(environment):
    result = evaluate(environment,
        'MATCH (h:Host) WITH collect({host:h.name,ram:h.hardware.memory.usable_bytes}) AS rows '
        'UNWIND rows[0..2] AS item RETURN item.host AS host,item.ram AS ram')
    assert len(result['rows']) == 2
    assert result['column_semantics']['ram']['kind'] == 'Memory'
    assert result['column_semantics']['ram']['field'] == 'usable_bytes'
    assert result['column_semantics']['ram']['unit'] in {'byte', 'bytes'}


@pytest.mark.parametrize("query", [
    "MATCH (i:Interface) RETURN keys(i.addresses) AS addresses",
    "RETURN keys([1,2]) AS addresses",
    "MATCH (i:Interface) UNWIND i.addresses AS a RETURN infra.inCidr(a,'192.0.2.0/24') AS in_net",
])
def test_collection_type_errors_are_rejected_before_execution(environment, query):
    with pytest.raises(QueryError):
        evaluate(environment, query)


def test_schema_catalogue_and_executable_typed_entry_collections_agree(environment):
    schema = GraphSchema(environment[0].schema)
    field = schema.document(["Interface"])["kinds"]["Interface"]["fields"]["addresses"]
    assert field["type"] == "list[Address]" and field["storage_type"] == "map[str -> Address]"
    assert "addresses:list[Address]" in schema.catalogue()
    assert evaluate(environment, "MATCH (i:Interface) UNWIND i.addresses AS a RETURN a.key AS ip")["rows"] == [{"ip": "192.0.2.1"}]


def test_virtual_map_keys_are_typed_and_documented(environment):
    schema = GraphSchema(environment[0].schema)
    assert schema.field("Address", "key") == "str"
    assert schema.document(["Address"])["kinds"]["Address"]["fields"]["key"]["type"] == "str"
    result = evaluate(environment, "MATCH (i:Interface) UNWIND i.addresses AS a RETURN a.key+'/'+toString(a.prefix) AS cidr")
    assert result["rows"] == [{"cidr": "192.0.2.1/24"}]


def test_incompatible_declared_path_is_an_error_even_when_optional(environment):
    with pytest.raises(QueryError, match="incompatible_relationship_path"):
        evaluate(environment, "MATCH (h:Host) OPTIONAL MATCH (h)-[:HAS_INTERFACES]->(i:Interface) RETURN i.name")
    # The valid nested path and Host shortcut remain ordinary graph queries.
    rows = evaluate(environment, "MATCH (h:Host)-[:HAS_NETWORK]->(:NetworkSection)-[:HAS_INTERFACES]->(i:Interface) RETURN i.name")
    assert len(rows["rows"]) == 2


def test_bridge_uplinks_keep_guest_taps_in_evidence_without_displaying_them(environment):
    from dataclasses import replace

    host = next(iter(environment[2].hosts.values()))
    host.network.interfaces["eth0"] = replace(host.network.interfaces["eth0"], kind="physical")
    host.network.interfaces["eth1"] = replace(host.network.interfaces["eth1"], kind="bridge",
                                                 members=("eth0", "vnet2"))
    query = ("MATCH (h:Host)-[:HAS_INTERFACE]->(i:Interface) WHERE h.name=$host AND i.kind='bridge' "
             "RETURN i.name AS interface,[m IN coalesce(i.members,[]) WHERE any(link IN h.network.interfaces "
             "WHERE link.name=m AND link.kind IN ['physical','vlan','aggregate']) | m] AS uplinks,"
             "i.members AS members")
    assert evaluate(environment, query, {"host": "alpha"})["rows"] == [
        {"interface": "eth1", "uplinks": ["eth0"], "members": ["eth0", "vnet2"]}]


@pytest.mark.parametrize("query,count", [
    ("RETURN 1 AS n UNION ALL RETURN 2 AS n UNION ALL RETURN 3 AS n", 3),
    ("RETURN 1 AS n UNION RETURN 1 AS n UNION RETURN 2 AS n", 2),
    ("UNWIND [1,2] AS n RETURN n LIMIT 1 UNION UNWIND [2,3] AS n RETURN n LIMIT 1", 3),
])
def test_union_cardinality_covers_all_branches_and_preserves_explicit_limits(environment, query, count):
    result = evaluate(environment, query)
    assert result["matched_row_count"] == count
    assert result["selection_limited"] == (len(result["rows"]) < count)


@pytest.mark.parametrize("indexed", [False, True])
def test_unlisted_interface_prefixes_remain_addresses_without_subnet_nodes(environment, indexed):
    from nerdush.topology2.records import Address
    from nerdush.topology2.merge import reindex
    snapshot = environment[2]
    host = next(iter(snapshot.hosts.values()))
    host.network.interfaces["eth1"].addresses.update({
        "198.51.100.7": Address(prefix=27), "2001:db8::1": Address(prefix=64), "203.0.113.8": Address(prefix=None)})
    if indexed:
        reindex(snapshot)
    forward = evaluate(environment, "MATCH (h:Host)-[:HAS_INTERFACE]->(i:Interface)-[:IN_SUBNET]->(s:Subnet) RETURN i.name AS interface,s.cidr AS cidr ORDER BY interface,cidr")
    assert forward["rows"] == [{"interface": "eth0", "cidr": "192.0.2.0/24"}]
    reverse = evaluate(environment, "MATCH (s:Subnet {cidr:'198.51.100.0/27'})<-[:IN_SUBNET]-(i:Interface) RETURN i.name AS interface")
    assert reverse["rows"] == []
    direct = evaluate(environment, "MATCH (i:Interface {name:'eth1'}) UNWIND i.addresses AS a "
                      "RETURN a.key AS ip,a.prefix AS prefix ORDER BY ip")
    assert direct["rows"] == [{"ip": "198.51.100.7", "prefix": 27},
                              {"ip": "2001:db8::1", "prefix": 64},
                              {"ip": "203.0.113.8", "prefix": None}]


def test_in_predicates_use_existing_postings_without_changing_unknown_coverage(environment):
    from nerdush.topology2.merge import reindex
    snapshot = environment[2]
    query = "MATCH (h:Host) WHERE h.hardware.memory.usable_bytes IN [512] RETURN h.name AS host"
    reindex(snapshot)
    indexed = evaluate(environment, query)
    snapshot.indexes = None
    scanned = evaluate(environment, query)
    assert indexed["rows"] == scanned["rows"] and indexed["coverage"] == scanned["coverage"]
    assert "hosts:hardware.memory.usable_bytes" in indexed["execution_metrics"]["indexed_fields"]


def test_lldp_on_empty_interface_neighbors_uses_only_declared_fields(environment):
    result = evaluate(environment, "MATCH (i:Interface)-[:LLDP]->(peer:Interface) RETURN i.name AS interface,peer.name AS peer")
    assert result["rows"] == []


@pytest.mark.parametrize("text, expected", [
    ("MATCH (h:Host) RETURN h.name AS name ORDER BY toLower(name)", [{"name": "alpha"}, {"name": "beta"}, {"name": "gamma"}]),
    ("MATCH (h:Host {name: $name}) RETURN h.name AS name", [{"name": "alpha"}]),
    ("MATCH (h:Host) RETURN count(*) AS hosts, count(DISTINCT h) AS unique, sum(h.hardware.memory.usable_bytes) AS bytes", [{"hosts": 3, "unique": 3, "bytes": 768}]),
    ("MATCH (h:Host) WHERE h.name='missing' RETURN count(*) AS hosts, sum(h.hardware.memory.usable_bytes) AS bytes", [{"hosts": 0, "bytes": 0}]),
    ("MATCH (h:Host) OPTIONAL MATCH (h)-[:HAS_INTERFACE]->(i:Interface) RETURN h.name AS host, count(i) AS interfaces ORDER BY host", [{"host": "alpha", "interfaces": 2}, {"host": "beta", "interfaces": 0}, {"host": "gamma", "interfaces": 0}]),
    ("MATCH (h:Host)-[:HAS_INTERFACE]->(i:Interface)-[:IN_SUBNET]->(s:Subnet) RETURN h.name AS host, i.name AS interface, s.cidr AS cidr", [{"host": "alpha", "interface": "eth0", "cidr": "192.0.2.0/24"}]),
    ("MATCH (i:Interface)<-[:HAS_INTERFACE]-(h:Host) RETURN i.name AS interface, h.name AS host ORDER BY interface", [{"interface": "eth0", "host": "alpha"}, {"interface": "eth1", "host": "alpha"}]),
    ("MATCH (h:Host)-[:HAS_ZFS_POOL]->(p:ZfsPool)-[:HAS_FILESYSTEMS*1..5]->(d:Dataset) RETURN h.name AS host, d.key AS dataset ORDER BY dataset", [{"host": "alpha", "dataset": "home"}, {"host": "alpha", "dataset": "user"}]),
    ("MATCH (h:Host) UNWIND h.network.interfaces AS i UNWIND i.addresses AS a RETURN h.name AS host, a.key AS ip", [{"host": "alpha", "ip": "192.0.2.1"}]),
    ("UNWIND [1,2,2,null] AS n WITH DISTINCT n WHERE n IS NOT NULL RETURN sum(n) AS total", [{"total": 3}]),
    ("RETURN 1 AS n UNION RETURN 1 AS n", [{"n": 1}]),
    ("RETURN 1 AS n UNION ALL RETURN 1 AS n", [{"n": 1}, {"n": 1}]),
    ("RETURN [x IN [1,2,3] WHERE x > 1 | x * 2] AS values, all(x IN [1,2] WHERE x > 0) AS valid", [{"values": [4,6], "valid": True}]),
    ("RETURN reduce(s=0, x IN [1,2,3] | s+x) AS total", [{"total": 6}]),
    ("MATCH (h:Host) WHERE EXISTS { MATCH (h)-[:HAS_INTERFACE]->(:Interface) } RETURN h.name AS name", [{"name": "alpha"}]),
    ("MATCH (h:Host) CALL { WITH h RETURN h.name AS name } RETURN name ORDER BY name", [{"name": "alpha"}, {"name": "beta"}, {"name": "gamma"}]),
    ("RETURN infra.perf('mem=10B;20;30', 'mem') AS value", [{"value": 10.0}]),
])
def test_pipelines(environment, text, expected):
    assert evaluate(environment, text, {"name": "alpha"})["rows"] == expected


@pytest.mark.parametrize("text, message", [
    ("MATCH (h:Host) WHERE false RETURN h.type", "unknown_field"),
    ("MATCH (h:Host) WHERE false RETURN h.is_physical", "unknown_field"),
    ("MATCH (h:Host) RETURN h.missing", "unknown_field"),
    ("MATCH (h:Imaginary) RETURN h", "unknown_label"),
    ("MATCH (h:Host)-[:MADE_UP]->(x) RETURN x", "unknown_relationship"),
    ("RETURN size(1,2)", "invalid_function_arity"),
    ("RETURN $missing", "missing_parameter"),
    ("MATCH (h:Host) DELETE h", "unsupported"),
    ("RETURN 1; RETURN 2", "one Cypher query"),
])
def test_errors_precede_empty_execution(environment, text, message):
    with pytest.raises(QueryError, match=message):
        evaluate(environment, text)


@pytest.mark.parametrize("text,expected", [
    ("RETURN -7/3 AS n,-7%3 AS r,7/-3 AS other", [{"n": -2, "r": -1, "other": -2}]),
    ("RETURN -2^2 AS power,2^3^2 AS right_associative,toString(true) AS flag", [{"power": 4.0, "right_associative": 512.0, "flag": "true"}]),
    ("UNWIND [1,2,3] AS n RETURN sum(n)/count(n) AS mean", [{"mean": 2}]),
    ("MATCH (h:Host) RETURN h.name AS host,h.name+toString(count(*)) AS summary ORDER BY host", [{"host": "alpha", "summary": "alpha1"}, {"host": "beta", "summary": "beta1"}, {"host": "gamma", "summary": "gamma1"}]),
])
def test_numeric_and_explicit_grouping_semantics(environment,text,expected):
    assert evaluate(environment,text)['rows']==expected


@pytest.mark.parametrize("text,message", [
    ("MATCH (h:Host) RETURN h.name+toString(count(*))", "non_grouping_aggregate_operand"),
    ("RETURN count(DISTINCT *)", "DISTINCT_requires_aggregate_value"),
    ("RETURN 1e999 AS n", "nonfinite_number_literal"),
    ("RETURN labels(1)", "invalid_function_arguments"),
])
def test_invalid_expressions_are_explicit(environment,text,message):
    with pytest.raises(QueryError,match=message):
        evaluate(environment,text)


@pytest.fixture
def service(environment, settings):
    graph, repository, _, _, _ = environment
    graph.begin_scope("turn")
    return InfrastructureQueryService(graph, None, repository, priority=("cache",), enabled=lambda _: True,
        standard=settings.agent.interface_standard, settings=settings.agent.infrastructure_query,
        declaration=settings.agent.e0_declaration)


async def test_measurement_metadata_survives_a_retained_map_collection(service):
    first = await service.query(
        'MATCH (h:Host) WITH collect({host:h.name,ram:h.hardware.memory.usable_bytes}) AS rows '
        'RETURN rows[0..2] AS first_five', scope='turn')
    second = await service.query(
        'CALL topology.result($ref) YIELD row UNWIND row.first_five AS item '
        'RETURN item.host AS host,item.ram AS ram', parameters={'ref': first['result_ref']}, scope='turn')
    metadata = service.result(second['result_ref'], scope='turn')['column_semantics']['ram']
    assert metadata['kind'] == 'Memory' and metadata['field'] == 'usable_bytes'
    assert metadata['unit'] in {'byte', 'bytes'}


@pytest.mark.asyncio
async def test_generation_failures_follow_query_dependencies_including_empty_inputs(service, environment):
    """DNS enrichment cannot invalidate unrelated inventory or hide DNS gaps."""
    snapshot = environment[2]
    snapshot.source_failures = {'dns': 'resolver timeout'}
    for query in ("MATCH (h:Host) WHERE h.name='alpha' RETURN h.name AS host",
                  "MATCH (h:Host) WHERE h.name='missing' RETURN count(h) AS count"):
        result = await service.query(query, scope='turn')
        assert result['query_complete'] is True, result['issues']
        assert not result['issues']
    dns = await service.query('MATCH (d:DnsResolution) RETURN count(d) AS count', scope='turn')
    assert dns['rows'] == [{'count': 0}] and dns['query_complete'] is False
    assert any(issue['source'] == 'dns' for issue in dns['issues'])
    assert dns['coverage']['objects'] == 'partial'
    snapshot.source_failures = {'all_services': 'service read failed'}
    independent = await service.query("MATCH (h:Host) RETURN h.name AS host", scope='turn')
    assert independent['query_complete'] is True, independent['issues']
    dependent = await service.query("MATCH (s:Service) RETURN count(s) AS count", scope='turn')
    assert dependent['query_complete'] is False
    snapshot.source_failures = {'all_hosts': 'transport unavailable'}
    hosts = await service.query("MATCH (h:Host) WHERE h.name='missing' RETURN count(h) AS count", scope='turn')
    assert hosts['query_complete'] is False


@pytest.mark.parametrize('indexed', [False, True])
def test_lldp_diagnostics_follow_traversed_owner_and_keep_zero_match_gaps(environment, indexed):
    """A successful owner's links do not inherit another owner's unresolved link."""
    from nerdush.topology2.records import Port, LldpNeighbor
    from nerdush.topology2.merge import reindex
    first, second, third = environment[2].hosts.values()
    first.hardware.ports['a'] = Port(name='a', lldp_neighbors=[LldpNeighbor(system='beta', port='b')])
    second.hardware.ports['b'] = Port(name='b')
    third.hardware.ports['c'] = Port(name='c', lldp_neighbors=[LldpNeighbor(system='missing', port='z')])
    if indexed:
        reindex(environment[2])
    query = "MATCH (h:Host)-[:HAS_PORT]->(p:Port)-[:LLDP]->(q:Port) WHERE h.name=$host RETURN p.name AS port,q.name AS peer"
    good = evaluate(environment, query, {'host': 'alpha'})
    assert good['rows'] == [{'port': 'a', 'peer': 'b'}]
    assert not good['issues'] and good['query_complete'] is True
    gap = evaluate(environment, query, {'host': 'gamma'})
    assert gap['rows'] == [] and gap['query_complete'] is False
    assert {issue['host'] for issue in gap['issues']} == {'gamma'}


@pytest.mark.asyncio
async def test_saved_cypher_keeps_generation_and_original_selection_evidence(service, environment):
    """A local constant projection still depends on its original filtered scope."""
    old = '2026-10-01T00:00:00+00:00'
    environment[2].inventory_origins = {('alpha', 'hardware'): {
        'memory.usable_bytes': {'source': 'ansible_facts', 'attempted_at': old, 'observed_at': old, 'state': 'ok'}}}
    selected = await service.query('MATCH (h:Host) WHERE h.hardware.memory.usable_bytes>300 RETURN h.name AS host', scope='turn')
    saved = service.result(selected['result_ref'], scope='turn')
    again = await service.query('CALL topology.result($ref) YIELD row RETURN 1 AS value',
                               parameters={'ref': selected['result_ref']}, scope='turn')
    assert again['generation'] == selected['generation'] == 'g1'
    assert again['source_dependencies'][0]['generation'] == 'g1'
    full = service.result(again['result_ref'], scope='turn')
    ids = full['observations']['selection']['evidence_ids']
    assert ids and all(key in full['observations']['groups'] for key in ids)
    assert set(saved['observations']['selection']['evidence_ids']) <= set(ids)
    assert {full['observations']['groups'][key]['source_observed_at'] for key in ids} == {old}


@pytest.mark.asyncio
async def test_saved_generations_remain_explicit_across_republication_and_joins(service, environment):
    """A saved selection is not refreshed by publishing a later resident generation."""
    from nerdush.topology2.repository import ResidentGraph
    first = await service.query('MATCH (h:Host) RETURN h.name AS host', scope='turn')
    environment[1]._resident = ResidentGraph(environment[2], 'g2', 'later-publication')
    second = await service.query('MATCH (h:Host) RETURN h.name AS host', scope='turn')
    again = await service.query('CALL topology.result($ref) YIELD row RETURN row.host AS host',
                                parameters={'ref': first['result_ref']}, scope='turn')
    assert again['generation'] == 'g1'
    joined = await service.query('CALL topology.result($left) YIELD row AS a CALL topology.result($right) YIELD row AS b WHERE a.host=b.host RETURN a.host AS host',
                                 parameters={'left': first['result_ref'], 'right': second['result_ref']}, scope='turn')
    assert 'generation' not in joined
    assert {item['generation'] for item in joined['source_dependencies']} == {'g1', 'g2'}
    hybrid = await service.query('CALL topology.result($ref) YIELD row MATCH (h:Host) WHERE h.name=row.host RETURN h.name AS host',
                                 parameters={'ref': first['result_ref']}, scope='turn')
    assert 'generation' not in hybrid
    assert {item['generation'] for item in hybrid['source_dependencies']} == {'g1', 'g2'}
    repeated = await service.query('CALL topology.result($ref) YIELD row RETURN row.host AS host',
                                   parameters={'ref': hybrid['result_ref']}, scope='turn')
    assert 'generation' not in repeated
    assert repeated['source_dependencies'][0]['generations'] == ['g1', 'g2']


def test_lldp_incoming_gaps_keep_possible_destination_scope(environment):
    """Reverse traversal keeps unresolved incoming observations for the queried peer."""
    from nerdush.topology2.records import Port, LldpNeighbor
    first, second, third = environment[2].hosts.values()
    first.hardware.ports['a'] = Port(name='a', lldp_neighbors=[LldpNeighbor(system='beta', port='missing-port')])
    second.hardware.ports['b'] = Port(name='b')
    third.hardware.ports['c'] = Port(name='c')
    query = "MATCH (h:Host)-[:HAS_PORT]->(p:Port)<-[:LLDP]-(q:Port) WHERE h.name=$host RETURN count(q) AS count"
    gap = evaluate(environment, query, {'host': 'beta'})
    assert gap['rows'] == [{'count': 0}] and gap['query_complete'] is False
    unrelated = evaluate(environment, query, {'host': 'gamma'})
    assert unrelated['rows'] == [{'count': 0}] and unrelated['query_complete'] is True


@pytest.mark.asyncio
async def test_public_population_and_complete_retained_result(service):
    result = await service.query("MATCH (h:Host) RETURN h.name AS host ORDER BY host", scope="turn")
    assert result["execution_status"] == "complete", result
    assert result["preview"]["total_rows"] == 3
    assert len(result["rows"]) == 2
    assert service.result(result["result_ref"], scope="turn")["rows"][-1] == {"host": "gamma"}
    second = await service.query("CALL topology.result($ref) YIELD row RETURN count(row) AS hosts",
                                 parameters={"ref": result["result_ref"]}, scope="turn")
    assert second["rows"] == [{"hosts": 3}], second
    targets = await service.query("MATCH (m:MonitoringTarget) RETURN m.name AS name", scope="turn")
    assert targets["rows"] == [{"name": "ping"}]


@pytest.mark.asyncio
async def test_explicit_paging_and_resource_bounds_never_silently_sample(service):
    result=await service.query('MATCH (h:Host) RETURN h.name AS host ORDER BY host DESC SKIP 1 LIMIT 1',scope='turn')
    assert result['rows']==[{'host':'beta'}]
    assert result['selection_limited'] is True
    count=await service.query('CALL topology.result($ref) YIELD row RETURN count(row) AS selected',parameters={'ref':result['result_ref']},scope='turn')
    assert count['rows']==[{'selected':1}] and count['selection_limited'] is True
    service.graph.limits=service.graph.limits.model_copy(update={'max_rows':1})
    failed=await service.query('MATCH (h:Host) RETURN h.name AS host',scope='turn')
    assert failed['execution_status']=='failed' and failed['rows']==[]
    assert 'result_row_limit' in str(failed['issues'])


@pytest.mark.asyncio
async def test_public_catalog_and_private_transport_boundary(service):
    before = deepcopy(service.graph.schema.kinds)
    result = await service.query("CALL topology.schema('Host')", scope="turn")
    assert result["catalog"]["query_language"] == "cypher", result
    assert set(result["catalog"]["kinds"]) == {"Host"}
    assert "machine_type" in result["catalog"]["kinds"]["Host"]["fields"]
    assert service.graph.schema.kinds == before
    bad = await service.query("GET hosts", scope="turn")
    assert bad["execution_status"] == "failed"


@pytest.mark.asyncio
async def test_two_saved_selections_join_using_complete_rows(service):
    first = await service.query("MATCH (h:Host) RETURN h.name AS host", scope="turn")
    second = await service.query("MATCH (h:Host) RETURN h.name AS host, h.hardware.memory.usable_bytes AS bytes", scope="turn")
    joined = await service.query("CALL topology.result($left) YIELD row AS a CALL topology.result($right) YIELD row AS b WHERE a.host=b.host RETURN a.host AS host, b.bytes AS bytes ORDER BY host",
        parameters={"left": first["result_ref"], "right": second["result_ref"]}, scope="turn")
    assert service.result(joined["result_ref"], scope="turn")["rows"] == [
        {"host": "alpha", "bytes": 512}, {"host": "beta", "bytes": 256}, {"host": "gamma", "bytes": None}], joined


@pytest.mark.asyncio
async def test_procedure_column_projection_and_parameters(service):
    result = await service.query("CALL infrastructure.collection('hosts', {freshness:'snapshot', columns:['name']}) YIELD row RETURN row.name AS host ORDER BY host", scope="turn")
    assert result["preview"]["total_rows"] == 3, result
    assert result["rows"] == [{"host": "alpha"}, {"host": "beta"}]
    injection = await service.query("MATCH (h:Host {name:$name}) RETURN count(h) AS hosts", scope="turn",
                                    parameters={"name": "alpha'}) DELETE h //"})
    assert injection["rows"] == [{"hosts": 0}], injection


@pytest.mark.parametrize('text', [
    "MATCH (h:Host {name:'alpha'}) RETURN h.name AS host",
    "MATCH (h:Host) WHERE h.hardware.memory.usable_bytes=512 RETURN h.name AS host ORDER BY host",
    "MATCH (i:Interface)<-[:HAS_INTERFACE]-(h:Host) RETURN h.name AS host,i.name AS interface ORDER BY host,interface",
    "MATCH (h:Host)-[:HAS_ZFS_POOL]->(p:ZfsPool)-[:HAS_FILESYSTEMS*1..5]->(d:Dataset) RETURN d.key AS key ORDER BY key",
    "MATCH (d:Dataset) RETURN d.key AS key ORDER BY key",
    "MATCH (s:SourceMetadata) RETURN s.adapter AS adapter",
])
def test_indexes_and_traversal_have_identical_rows_and_coverage(environment, text):
    from nerdush.topology2.merge import reindex
    snapshot=environment[2]
    reindex(snapshot)
    indexed=evaluate(environment,text)
    snapshot.indexes=None
    traversal=evaluate(environment,text)
    assert indexed['rows']==traversal['rows']
    assert indexed['coverage']==traversal['coverage']
    if "usable_bytes=512" in text:
        assert indexed['execution_metrics']['indexed_fields']
        assert indexed['coverage']['unknown_filters']==1


def test_lldp_mac_resolution_keeps_ambiguity(environment):
    from nerdush.topology2.records import Port,LldpNeighbor
    first,second,*_=environment[2].hosts.values()
    first.hardware.ports['eth0']=Port(name='eth0',mac='00:11:22:33:44:55',lldp_neighbors=[LldpNeighbor(system='beta',port='AA:BB:CC:DD:EE:FF')])
    second.hardware.ports['eth1']=Port(name='eth1',mac='aa:bb:cc:dd:ee:ff')
    text="MATCH (a:Host)-[:HAS_PORT]->(p:Port)-[:LLDP]->(q:Port)<-[:HAS_PORT]-(b:Host) RETURN a.name AS host,b.name AS peer,q.name AS port"
    assert evaluate(environment,text)['rows']==[{'host':'alpha','peer':'beta','port':'eth1'}]
    second.hardware.ports['eth2']=Port(name='eth2',mac='aa:bb:cc:dd:ee:ff')
    result=evaluate(environment,text)
    assert result['rows']==[]
    assert result['coverage']['objects']=='partial'
    assert result['issues'][0]['code']=='unresolved_lldp_peer'


@pytest.mark.asyncio
async def test_operand_origins_survive_aggregation_and_retained_transformation(service,environment):
    from datetime import UTC,datetime,timedelta
    snapshot=environment[2]
    old=(datetime.now(UTC)-timedelta(days=2)).isoformat()
    snapshot.inventory_origins={('alpha','hardware'):{'memory.usable_bytes':{'source':'ansible_facts','attempted_at':old,'observed_at':old,'state':'ok'}},
        ('beta','hardware'):{'memory.usable_bytes':{'source':'check_mk','attempted_at':old,'observed_at':old,'state':'ok'}}}
    result=await service.query('MATCH (h:Host) RETURN sum(h.hardware.memory.usable_bytes) AS bytes,count(h.hardware.memory.usable_bytes) AS known',scope='turn')
    full=service.result(result['result_ref'],scope='turn')
    assert full['rows']==[{'bytes':768,'known':2}]
    assert full['coverage']['fields']=='partial'  # gamma's measurement is unknown
    groups=full['observations']['groups']
    ids=full['observations']['row_overrides']['0']['cells']['bytes']['evidence_ids']
    assert {groups[key]['source'] for key in ids}=={'ansible_facts','check_mk'}
    assert all(groups[key]['source_observed_at']==old for key in ids)
    again=await service.query('CALL topology.result($ref) YIELD row RETURN row.bytes/1024.0 AS kib',parameters={'ref':result['result_ref']},scope='turn')
    assert again['rows']==[{'kib':0.75}]
    assert again['coverage']['fields']=='partial'
    assert {origin['source_observed_at'] for origin in again['observations']['groups'].values() if origin.get('source_observed_at')}=={old}, again['observations']


@pytest.mark.asyncio
async def test_scope_isolation_and_static_errors_precede_source_reads(service):
    first=await service.query('MATCH (h:Host) RETURN h.name AS host',scope='turn')
    wrong=await service.query('CALL topology.result($ref) YIELD row RETURN row.host AS host',parameters={'ref':first['result_ref']},scope='another')
    assert wrong['execution_status']=='failed'
    from unittest.mock import AsyncMock
    original=service._query_legacy
    service._query_legacy=AsyncMock(wraps=original)
    invalid=await service.query("CALL infrastructure.collection('hosts', {columns:['name']}) YIELD row MATCH (h:Host) WHERE false RETURN h.type",scope='turn')
    assert invalid['execution_status']=='failed'
    service._query_legacy.assert_not_awaited()


@pytest.mark.asyncio
async def test_exists_honors_resident_availability_and_never_acquires_sources(service):
    service.enabled=lambda _:False
    result=await service.query('RETURN EXISTS { MATCH (h:Host) RETURN h } AS present',scope='turn')
    assert result['execution_status']=='failed'
    assert 'resident_source_disabled' in str(result['issues'])
    hidden=await service.query("RETURN EXISTS { CALL infrastructure.collection('hosts') YIELD row RETURN row } AS present",scope='turn')
    assert hidden['execution_status']=='failed'
    assert 'source_CALL_not_allowed_in_EXISTS' in str(hidden['issues'])


@pytest.mark.asyncio
async def test_documented_saved_left_and_anti_joins(service):
    left=await service.query('MATCH (h:Host) RETURN h.name AS host',scope='turn')
    right=await service.query("MATCH (h:Host {name:'alpha'}) RETURN h.name AS host,1 AS state",scope='turn')
    base='CALL topology.result($left) YIELD row AS a CALL { CALL topology.result($right) YIELD row AS b RETURN collect(b) AS right_rows } '
    parameters={'left':left['result_ref'],'right':right['result_ref']}
    joined=await service.query(base+'WITH a,[b IN right_rows WHERE b.host=a.host | b] AS matches UNWIND CASE WHEN size(matches)=0 THEN [null] ELSE matches END AS b RETURN a.host AS host,b.state AS state ORDER BY host',parameters=parameters,scope='turn')
    assert service.result(joined['result_ref'],scope='turn')['rows']==[{'host':'alpha','state':1},{'host':'beta','state':None},{'host':'gamma','state':None}]
    anti=await service.query(base+'WITH a,right_rows WHERE NOT any(b IN right_rows WHERE b.host=a.host) RETURN a.host AS host ORDER BY host',parameters=parameters,scope='turn')
    assert anti['rows']==[{'host':'beta'},{'host':'gamma'}],anti


@pytest.mark.asyncio
async def test_read_only_tool_indexes_complete_schema_and_forwards_parameters(service):
    import json
    from unittest.mock import AsyncMock
    from nerdush.agent.infrastructure_tool import register_infrastructure_tool
    from nerdush.config import ToolLoggingSettings
    from nerdush.tool_runtime import tool_request_scope
    service.query=AsyncMock(wraps=service.query)
    tool=register_infrastructure_tool(service,tool_logging=ToolLoggingSettings(enabled=False),tool_result_encoding='json',standard=service.standard,declaration=service.declaration)
    for kind,definition in service.graph.schema.kinds.items():
        assert kind in tool.description
    catalogue=await service.query('CALL topology.catalog()',scope='schema-index')
    for kind,definition in service.graph.schema.kinds.items():
        assert set(definition['fields']) <= set(catalogue['catalog']['kinds'][kind]['fields'])
    assert 'SourcePatch' in tool.description and 'LLDP' in tool.description
    assert set(tool.args_schema.model_fields)=={'query','parameters','freshness'}
    with tool_request_scope('cypher-tool',interface_standard=service.standard):
        result=json.loads(await tool.ainvoke({'query':'MATCH (h:Host {name:$host}) RETURN h.name AS host','parameters':{'host':'beta'}}))
    assert result['rows']==[{'host':'beta'}]
    assert service.query.await_args.kwargs['parameters']=={'host':'beta'}


@pytest.mark.asyncio
async def test_source_problem_procedure_preserves_complete_command_report(settings):
    from test_infrastructure_engine import engine,Live
    service=engine(settings,[],Live())
    async def run(name,**kwargs):
        return [{'name':'node1','state':1,'plugin_output':'down','last_check':123}] if name.endswith('hosts') else [{'host_name':'node1','description':'Disk','state':2,'plugin_output':'full','last_check':123}]
    service.repository.reader.run=run
    text=settings.agent.action_catalog.document['commands']['live_crit']['query']
    result=await service.query(text,parameters={'host':None},scope='turn')
    assert result['execution_status'] in {'complete','partial'},result
    full=service.result(result['result_ref'],scope='turn')
    assert {row['state'] for row in full['rows']}=={'DOWN','CRIT'}
    assert full['counts']=={'services':1,'hosts':1}
    assert full['filters']['actionable'] is True
    filtered=await service.query("CALL topology.result($ref) YIELD row WHERE row.state='CRIT' RETURN row.host AS host",parameters={'ref':result['result_ref']},scope='turn')
    assert filtered['rows']==[{'host':'node1'}]
    assert 'counts' not in filtered


@pytest.mark.asyncio
async def test_subnet_membership_retains_original_address_observation(service, environment):
    from datetime import UTC, datetime, timedelta
    from nerdush.topology2.records import Address, Subnet
    snapshot = environment[2]
    host = next(iter(snapshot.hosts.values()))
    host.network.interfaces["eth1"].addresses["198.51.100.7"] = Address(prefix=27)
    snapshot.subnets["lab"] = Subnet(cidr="198.51.100.0/27", declaration="configured")
    observed = (datetime.now(UTC)-timedelta(days=2)).isoformat()
    snapshot.inventory_origins = {(host.name, "network"): {"interfaces.eth1.addresses.198.51.100.7.prefix": {
        "source": "ansible_facts", "attempted_at": observed, "observed_at": observed, "state": "ok"}}}
    from nerdush.topology2.merge import reindex
    reindex(snapshot)
    result = await service.query("MATCH (i:Interface)-[:IN_SUBNET]->(s:Subnet {cidr:'198.51.100.0/27'}) RETURN s.cidr AS cidr", scope="turn")
    assert result["rows"] == [{"cidr": "198.51.100.0/27"}]
    assert any(group.get("source_observed_at") == observed for group in result["observations"]["groups"].values())


@pytest.mark.asyncio
async def test_external_registration_uses_public_query_and_retains_source(service):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nerdush.infrastructure_query.external_network import ExternalNetworkDiagnostics

    stamp = "2026-11-29T14:00:00Z"
    rdap = SimpleNamespace(lookup=AsyncMock(return_value={
        "address": "8.8.8.8", "registrar": "registry.example", "observed_at": stamp,
    }))
    service.external_network = ExternalNetworkDiagnostics(
        SimpleNamespace(rdap_cache_ttl_seconds=60), False, rdap, None, probe_cache_ttl_seconds=15,
    )
    query = "CALL infrastructure.ipRegistration($ip) YIELD row RETURN row.address AS ip, row.registrar AS registry"
    params = {"ip": "8.8.8.8"}
    first = await service.query(query, parameters=params, scope="turn")
    assert first["rows"] == [{"ip": "8.8.8.8", "registry": "registry.example"}]
    assert first["source_backed"] and first["query_complete"]
    assert first["source_dependencies"][0]["source"] == "rdap"
    assert first["source_dependencies"][0]["observed_at"] == stamp
    saved = await service.query(
        "CALL topology.result($ref) YIELD row RETURN row.registry AS registry",
        parameters={"ref": first["result_ref"]}, scope="turn",
    )
    assert saved["rows"] == [{"registry": "registry.example"}]
    assert (await service.query(query, parameters=params, scope="turn", freshness="snapshot"))[
        "execution_status"] == "failed"
    rdap.lookup.assert_awaited_once_with("8.8.8.8", force_refresh=False)


@pytest.mark.asyncio
async def test_external_probe_only_passes_registered_target_options(service):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nerdush.agent.service import _configured_infrastructure_sources
    from nerdush.infrastructure_query.external_network import ExternalNetworkDiagnostics
    from nerdush.tool_runtime import tool_request_scope

    targets = {"endpoint.example": object()}
    probe = SimpleNamespace(query_external=AsyncMock(return_value={
        "target": "endpoint.example", "probe": "http", "http_status": 403,
        "source": "monitoring", "success": False,
    }))
    service.external_network = ExternalNetworkDiagnostics(
        SimpleNamespace(targets=targets), False, None, probe, probe_cache_ttl_seconds=15,
    )
    query = ("CALL infrastructure.networkProbe($target, 'http', $options) YIELD row "
             "RETURN row.http_status AS status, row.success AS success")
    parameters = {"target": "endpoint.example", "options": {"port": 443}}
    enabled_sources = _configured_infrastructure_sources(service)
    assert "network_probe" in enabled_sources
    capabilities = "CALL infrastructure.capabilities()"
    with tool_request_scope("denied-probe", enabled_collector_sources=enabled_sources - {"network_probe"}):
        catalogue = await service.query(capabilities, scope="turn")
        assert not catalogue["catalog"]["external_network"]["probes_enabled"]
        denied = await service.query(query, parameters=parameters, scope="turn", freshness="live")
        assert not denied["query_complete"]
        assert "external_network_probes_disabled" in str(denied["issues"])
    probe.query_external.assert_not_awaited()

    with tool_request_scope("allowed-probe", enabled_collector_sources=enabled_sources):
        catalogue = await service.query(capabilities, scope="turn")
        assert catalogue["catalog"]["external_network"]["probes_enabled"]
        result = await service.query(query, parameters=parameters, scope="turn", freshness="live")
    assert result["query_complete"]
    assert result["rows"] == [{"status": 403, "success": False}]
    invalid = await service.query(query, parameters={**parameters, "options": {"port": True}}, scope="turn")
    assert invalid["execution_status"] == "failed"
    probe.query_external.assert_awaited_once_with(
        "endpoint.example", "http", targets=targets, ipv6=False, port=443, force_refresh=True,
    )
