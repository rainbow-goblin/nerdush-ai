"""Typed identity survives the real query, selection, transcript and archive paths."""
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fakeredis.aioredis import FakeRedis
from pydantic import ValidationError

from nerdush.config import Topology2QuerySettings
from nerdush.agent.runtime_context import AgentRuntimeContext
from nerdush.agent.segment_tools import build_conversation_segment_tools
from nerdush.infrastructure_query.cypher import CypherRequest
from nerdush.infrastructure_query.engine import InfrastructureQueryService
from nerdush.memory.conversation_segments import SegmentPassport, TopologyReference
from nerdush.memory.selections import SelectionArchive
from nerdush.memory.session_records import SessionMessageRecord
from nerdush.topology2.identity import EntityReference
from nerdush.topology2.query import GraphQueryService
from nerdush.topology2.class_factory import from_mapping, default_declaration
from nerdush.topology2.records import Port, Snapshot
from nerdush.topology2.merge import reindex

from test_infrastructure_engine import settings as settings
from test_segment_manager import system, freeze
from test_topology2_entity_identity import graph, repository


def service(settings, snapshot, declaration):
    repo = repository(snapshot, declaration)
    query = GraphQueryService(repo, Topology2QuerySettings())
    return InfrastructureQueryService(query, None, repo, priority=["cache"], enabled=lambda _: True,
        standard=settings.agent.interface_standard, settings=settings.agent.infrastructure_query)


@pytest.mark.asyncio
async def test_query_refs_are_retained_without_changing_rows_or_default_preview(settings):
    snapshot, declaration = graph({"slot": {"cluster": "a", "uid": "uid", "name": "worker"}})
    infra = service(settings, snapshot, declaration)
    preview = await infra.query("MATCH (n:FixtureObject) RETURN n.name AS name", scope="turn")
    assert preview["rows"] == [{"name": "worker"}]
    assert "entity_references" not in preview
    full = infra.result(preview["result_ref"], scope="turn")
    refs = full["entity_references"]
    assert len(refs) == 1
    assert EntityReference.parse(next(iter(refs))).kind == "FixtureObject"
    archive = SelectionArchive(Topology2QuerySettings(), FakeRedis())
    assert await archive.save("thread", {preview["result_ref"]: full}, {})
    assert (await archive.load("thread"))["results"][preview["result_ref"]]["entity_references"] == refs


@pytest.mark.asyncio
async def test_grouped_scalar_does_not_stamp_a_representative_member_identity(settings):
    snapshot, declaration = graph({
        "one": {"cluster": "a", "uid": "one", "name": "worker"},
        "two": {"cluster": "a", "uid": "two", "name": "worker"},
    })
    infra = service(settings, snapshot, declaration)
    preview = await infra.query(
        "MATCH (n:FixtureObject) RETURN n.name AS name,count(n) AS objects", scope="turn")
    assert preview["rows"] == [{"name": "worker", "objects": 2}]
    assert not infra.result(preview["result_ref"], scope="turn")["entity_references"]
    unique = await infra.query(
        "MATCH (n:FixtureObject) WITH n.uid AS uid,count(n) AS objects RETURN uid,objects", scope="turn")
    assert len(infra.result(unique["result_ref"], scope="turn")["entity_references"]) == 2


@pytest.mark.asyncio
async def test_explicit_function_and_resolution_share_the_pinned_canonical_object(settings):
    snapshot, declaration = graph({"slot": {"cluster": "a", "uid": "old", "name": "worker"}})
    infra = service(settings, snapshot, declaration)
    preview = await infra.query("MATCH (n:FixtureObject) RETURN infra.entityRef(n) AS ref", scope="turn")
    token = preview["rows"][0]["ref"]
    assert EntityReference.parse(token).key == (("uid", "old"),)
    request = CypherRequest(infra,
        "CALL topology.resolveIdentity($ref) YIELD row RETURN row.status AS status,row.reference AS ref",
        {"ref": token}, "snapshot", "resolve")
    replacement, _ = graph({"slot": {"cluster": "a", "uid": "new", "name": "worker"}}, generation="g2")
    infra.repository._resident = type(infra.repository.capture())(replacement, "g2", "later")
    result = await request.run()
    assert result["rows"] == [{"status": "verified", "ref": token}]
    assert (await infra.repository.resolve_entity_identity(token))["status"] == "not_found"


@pytest.mark.asyncio
async def test_row_lookup_keeps_scope_generation_and_nullable_result_fields(settings):
    snapshot, declaration = graph({
        "a": {"cluster": "one", "uid": "A", "name": "worker"},
        "b": {"cluster": "two", "uid": "B", "name": "worker"},
    })
    infra = service(settings, snapshot, declaration)
    request = CypherRequest(infra,
        "UNWIND ['one','two','absent'] AS cluster "
        "CALL topology.resolveIdentity('worker',{kind:'FixtureObject',scope:{cluster:cluster}}) YIELD row "
        "RETURN cluster,row.status AS status,row.reference AS ref,row.entity_kind AS kind ORDER BY cluster",
        {}, "snapshot", "turn")
    replacement, _ = graph({"a": {"cluster": "one", "uid": "new", "name": "worker"}}, generation="g2")
    infra.repository._resident = type(infra.repository.capture())(replacement, "g2", "later")
    result = await request.run()
    rows = result['rows']
    assert rows[0] == {"cluster":"absent","status":"not_found","ref":None,"kind":None}
    assert [EntityReference.parse(row['ref']).key for row in rows[1:]] == [(('uid','A'),),(('uid','B'),)]
    assert result['generation'] == 'g1'


@pytest.mark.asyncio
async def test_composed_port_ref_is_exact_without_model_copying(settings):
    snapshot = host_graph('serial', generation='g1')
    host = next(iter(snapshot.hosts.values()))
    host.hardware.ports['eno1'] = Port(name='eno1')
    reindex(snapshot, generation='g1')
    infra = service(settings, snapshot, default_declaration())
    result = await infra.query("MATCH (p:Port) WITH infra.entityRef(p) AS ref "
        "CALL topology.resolveIdentity(ref) YIELD row "
        "RETURN ref,row.reference AS resolved,row.status AS status,row.entity_kind AS kind", scope='turn')
    row = result['rows'][0]
    assert row['ref'] == row['resolved']
    assert row['status'] == 'verified' and row['kind'] == 'Port'
    assert EntityReference.parse(row['ref']).scope == (('host_asset', host.asset),)
    assert len(host.asset.removeprefix('asset:sha256:')) == 64
    assert result['query_complete'] is True
    full = infra.result(result['result_ref'], scope='turn')
    assert full['entity_references'][row['ref']] == 'g1'
    assert full['source_attempts'] == ['resident']
    saved = await infra.query('MATCH (p:Port) RETURN p AS port', scope='turn')
    reused = await infra.query('CALL topology.result($saved) YIELD row '
        'WITH infra.entityRef(row.port) AS ref CALL topology.resolveIdentity(ref) YIELD row '
        'RETURN row.reference AS ref,row.status AS status', parameters={'saved':saved['result_ref']}, scope='turn')
    assert reused['rows'] == [{'ref':row['ref'],'status':'verified'}]


@pytest.mark.asyncio
async def test_composed_subnet_ref_resolves_without_a_host(settings):
    snapshot = from_mapping(Snapshot, {'subnets':{'NET8':{'network_id':'NET8','name':'NET8',
        'cidr':'192.168.8.0/22','declaration':'configured'}}})
    reindex(snapshot, generation='g1')
    infra = service(settings, snapshot, default_declaration())
    result = await infra.query('MATCH (s:Subnet) WITH infra.entityRef(s) AS ref '
        'CALL topology.resolveIdentity(ref) YIELD row RETURN ref,row.status AS status,'
        'row.entity_kind AS kind,row.record_key AS key,row.canonical_name AS name',scope='turn')
    assert len(result['rows'])==1
    row = result['rows'][0]
    assert {key:row[key] for key in ('status','kind','key','name')} == {
        'status':'verified','kind':'Subnet','key':'NET8','name':'NET8'}
    assert EntityReference.parse(row['ref']).generation=='g1'
    assert EntityReference.parse(row['ref']).scope==()


@pytest.mark.parametrize('selector,status', [
    ({'name': 'absent'}, 'not_found'),
    ('entity:v1:not-a-valid-token', 'invalid'),
    ('worker', 'ambiguous'),
])
async def test_sparse_identity_record_keeps_nullable_paths_through_saved_queries(settings, selector, status):
    snapshot, declaration = graph({
        'a': {'cluster': 'one', 'uid': 'A', 'name': 'worker'},
        'b': {'cluster': 'two', 'uid': 'B', 'name': 'worker'},
    })
    infra = service(settings, snapshot, declaration)
    first = await infra.query('CALL topology.resolveIdentity($selector,{kind:"FixtureObject"}) '
        'YIELD row RETURN row', parameters={'selector': selector}, scope='first')
    assert first['rows'][0]['row']['status'] == status
    full = infra.result(first['result_ref'], scope='first')
    assert 'canonical_name' in full['column_semantics']['row']['record_fields']
    archive = SelectionArchive(Topology2QuerySettings(), FakeRedis())
    assert await archive.save('thread', {first['result_ref']: full}, {})
    restored = await archive.load('thread')
    fresh = service(settings, snapshot, declaration)
    fresh.graph.begin_scope('second', inherited=restored['results'])
    second = await fresh.query('CALL topology.result($ref) YIELD row RETURN row',
        parameters={'ref': first['result_ref']}, scope='second')
    projected = await fresh.query('CALL topology.result($ref) YIELD row '
        'RETURN row.row.row.status AS status,row.row.row.canonical_name AS name,'
        'row.row.row.entity_kind AS kind,row.row.row.error AS error',
        parameters={'ref': second['result_ref']}, scope='second')
    assert projected['execution_status'] != 'failed', projected.get('issues')
    assert projected['rows'][0]['status'] == status
    assert projected['rows'][0]['name'] is None and projected['rows'][0]['kind'] is None
    assert fresh.result(first['result_ref'], scope='second')['rows'] == full['rows']


async def test_nested_scalar_refs_survive_real_query_selection_and_archive(settings):
    snapshot = host_graph('serial', generation='g1')
    host = next(iter(snapshot.hosts.values()))
    host.hardware.ports = {f'eno{i}': Port(name=f'eno{i}') for i in range(6)}
    snapshot.subnets = from_mapping(Snapshot, {'subnets': {
        'fixture': {'network_id': 'fixture', 'name': 'fixture', 'cidr': '192.0.2.0/24',
                    'declaration': 'configured'}}}).subnets
    reindex(snapshot, generation='g1')
    infra = service(settings, snapshot, default_declaration())
    first = await infra.query('MATCH (h:Host)-[:HAS_PORT]->(p:Port) '
        'WITH h,collect(p) AS ports MATCH (s:Subnet) RETURN h.name AS host,'
        'infra.entityRef(h) AS host_ref,[p IN ports | {name:p.name,ref:infra.entityRef(p)}] AS ports,'
        's.cidr AS subnet,infra.entityRef(s) AS subnet_ref', scope='turn')
    full = infra.result(first['result_ref'], scope='turn')
    exact = {r.token: 'g1' for r in snapshot.indexes.entities.by_address.values()
             if r.kind in {'Host', 'Port', 'Subnet'}}
    assert full['entity_references'] == exact
    assert len(full['rows'][0]['ports']) == 6 and len(exact) == 8
    archive = SelectionArchive(Topology2QuerySettings(), FakeRedis())
    assert await archive.save('thread', {first['result_ref']: full}, {})
    restored = await archive.load('thread')
    replacement = host_graph('replacement', generation='g2', asset_digit='2')
    fresh = service(settings, replacement, default_declaration())
    fresh.graph.begin_scope('replay', inherited=restored['results'])
    replay = await fresh.query('CALL topology.result($ref) YIELD row RETURN row.ports AS ports',
        parameters={'ref': first['result_ref']}, scope='replay')
    replay_full = fresh.result(replay['result_ref'], scope='replay')
    port_refs = {p['ref']: 'g1' for p in full['rows'][0]['ports']}
    assert port_refs.items() <= replay_full['entity_references'].items()
    assert replay_full['rows'] == [{'ports': full['rows'][0]['ports']}]
    assert (await fresh.repository.resolve_entity_identity(next(iter(port_refs))))['status'] == 'not_found'
    s = await system()
    s.manager.topology = infra.repository
    await s.sessions.persist_turn(s.thread, 'Remember selected objects', 'Host, six ports and subnet.',
        context_state={}, entity_references=full['entity_references'], entity_locators=full['entity_locators'])
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    passport = await s.store.get(job['chunk_id'])
    assert {r.reference for r in passport.topology_refs} == set(exact)
    assert sum(r.entity_kind == 'Port' for r in passport.topology_refs) == 6


@pytest.mark.asyncio
async def test_row_lookup_is_lazy_and_memoized_without_coercing_selector_types(settings):
    snapshot, declaration = graph({})
    infra = service(settings, snapshot, declaration)
    lookup = Mock(wraps=infra.repository.resolve_entity_identity_in)
    infra.repository.resolve_entity_identity_in = lookup
    empty = await infra.query('UNWIND [] AS ref CALL topology.resolveIdentity(ref) YIELD row RETURN row.status AS status', scope='turn')
    assert empty['rows'] == []
    lookup.assert_not_called()
    result = await infra.query('UNWIND [true,1,true,1] AS ref CALL topology.resolveIdentity(ref) YIELD row '
                               'RETURN row.status AS status', scope='turn')
    assert len(result['rows']) == 4
    assert lookup.call_count == 2
    assert [type(call.args[1]) for call in lookup.call_args_list] == [bool,int]


@pytest.mark.asyncio
async def test_source_calls_still_reject_row_arguments_before_any_acquisition(settings):
    snapshot, declaration = graph({})
    infra = service(settings, snapshot, declaration)
    infra._query_legacy = AsyncMock()
    result = await infra.query("CALL infrastructure.collection('hosts') YIELD row AS hosts "
        "WITH hosts.name AS host CALL infrastructure.collection('hosts',{host:host}) YIELD row RETURN row", scope='turn')
    assert result['execution_status'] == 'failed'
    assert 'procedure_arguments_require_constants_or_parameters' in str(result['issues'])
    infra._query_legacy.assert_not_awaited()


@pytest.mark.asyncio
async def test_retained_node_keeps_its_identity_when_current_worker_is_replaced(settings):
    snapshot, declaration = graph({"slot": {"cluster": "a", "uid": "old", "name": "worker"}})
    infra = service(settings, snapshot, declaration)
    preview = await infra.query("MATCH (n:FixtureObject) RETURN n AS node", scope="turn")
    full = infra.result(preview["result_ref"], scope="turn")
    assert set(full["rows"][0]["node"]) == {"label", "key", "properties"}
    old_token = next(iter(full["entity_references"]))
    replacement, _ = graph({"slot": {"cluster": "a", "uid": "new", "name": "worker"}}, generation="g2")
    infra.repository._resident = type(infra.repository.capture())(replacement, "g2", "later")
    result = await infra.query("CALL topology.result($saved) YIELD row RETURN infra.entityRef(row.node) AS ref,row.node.name AS name",
                              scope="turn", parameters={"saved": preview["result_ref"]})
    assert result["rows"] == [{"ref": old_token, "name": "worker"}]
    assert (await infra.repository.resolve_entity_identity(old_token))["status"] == "not_found"
    composed = await infra.query('CALL topology.result($saved) YIELD row WITH infra.entityRef(row.node) AS ref '
        'CALL topology.resolveIdentity(ref) YIELD row RETURN ref,row.status AS status',
        scope='turn', parameters={'saved':preview['result_ref']})
    assert composed['rows'] == [{'ref':old_token,'status':'not_found'}]


@pytest.mark.asyncio
async def test_structured_refs_survive_transcript_restart_archive_and_history_resolution():
    s = await system()
    snapshot, declaration = graph({"slot": {"cluster": "a", "uid": "uid", "name": "worker"}})
    s.manager.topology = repository(snapshot, declaration)
    exact = snapshot.indexes.entities.by_address[("objects", 0)]
    await s.sessions.persist_turn(s.thread, "Inspect the workload", "The workload is available.",
        context_state={}, request_id="typed", entity_references={exact.token: "g1"})
    records = await s.sessions.load_records(s.thread)
    assert records[1].entity_references == {exact.token: "g1"}
    # Metadata is retained even though the displayed prose has no opaque ID.
    assert exact.token not in records[1].content
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    passport = await s.store.get(job["chunk_id"])
    assert passport.schema_version == "v3"
    assert passport.topology_refs[0].entity_reference == exact.as_dict()
    restored = SegmentPassport.model_validate_json(passport.model_dump_json())
    current, _ = graph({"slot": {"cluster": "a", "uid": "uid", "name": "renamed"}}, generation="g2")
    repo = repository(current, declaration, generation="g2")
    result = await repo.resolve_history_reference(restored.topology_refs[0].model_dump())
    assert result["status"] == "verified" and result["historical"]
    old = passport.model_dump()
    old["schema_version"] = "v2"
    with pytest.raises(ValidationError):
        SegmentPassport.model_validate(old)


@pytest.mark.asyncio
@pytest.mark.parametrize('topology_available', [True,False])
async def test_archive_pages_expose_all_host_and_port_refs_with_explicit_coverage(topology_available):
    snapshot = host_graph('serial', generation='g1')
    host = next(iter(snapshot.hosts.values()))
    host.hardware.ports = {f'eno{i}':Port(name=f'eno{i}') for i in range(6)}
    reindex(snapshot, generation='g1')
    repo = repository(snapshot, default_declaration())
    exact = {ref.token:'g1' for ref in snapshot.indexes.entities.by_address.values()
             if ref.kind in {'Host','Port'}}
    s = await system()
    await s.sessions.persist_turn(s.thread,'Remember ports','Host and six ports.',context_state={},entity_references=exact)
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    tools = build_conversation_segment_tools(s.store,s.sessions,s.passports,s.settings,
                                             topology=repo if topology_available else None)
    read = tools[1].coroutine
    runtime = SimpleNamespace(context=AgentRuntimeContext('telegram','42',s.thread.rsplit(':',1)[-1],s.thread))
    cursor,seen,pages = None,[],[]
    while True:
        encoded = await read(chunk_id=job['chunk_id'],view='passport',cursor=cursor,max_tokens=1600,runtime=runtime)
        assert len(encoded) <= 1600*s.settings.chars_per_token
        page = json.loads(encoded)
        assert 'error' not in page, page
        coverage = page['topology_reference_coverage']
        assert coverage['total'] == len(exact) == 7
        assert coverage['offset'] == len(seen)
        assert coverage['returned'] == len(page['topology_references'])
        assert coverage['complete'] == page['complete']
        for ref in page['topology_references']:
            assert EntityReference.from_dict(ref['entity_reference']).token == ref['reference']
            assert ref['resolution']['status'] == ('verified' if topology_available else 'unavailable')
            seen.append(ref['reference'])
        pages.append(page)
        if page['complete']:
            assert page['next_cursor'] is None
            break
        assert page['next_cursor'] and page['next_cursor'] != cursor
        cursor = page['next_cursor']
    assert len(pages)>1 and len(seen)==len(set(seen)) and set(seen)==set(exact)
    assert any(EntityReference.parse(token).kind=='Port' for token in seen[3:])
    decoded = json.loads(base64.urlsafe_b64decode(pages[0]['next_cursor']+'='*(-len(pages[0]['next_cursor'])%4)))
    for change in ({'offset':True},{'revision':999},{'identity':'another-passport'},{'kind':'events'}):
        invalid = base64.urlsafe_b64encode(json.dumps({**decoded,**change}).encode()).decode().rstrip('=')
        rejected = json.loads(await read(chunk_id=job['chunk_id'],view='passport',cursor=invalid,max_tokens=1600,runtime=runtime))
        assert ('error' in rejected and 'cursor' in rejected['error']) or rejected.get('error')=='invalid_history_page_position'
    preview = json.loads(await read(chunk_id=job['chunk_id'],view='messages',max_tokens=1600,runtime=runtime))
    assert preview['complete'] is True  # Source text and reference streams have independent cursors.
    assert preview['topology_reference_coverage']['total']==7
    assert preview['topology_reference_coverage']['complete'] is False
    assert preview['topology_reference_coverage']['view']=='passport'


@pytest.mark.asyncio
async def test_oversized_archive_resolution_keeps_the_exact_identity_and_marks_omissions():
    s = await system()
    ref = EntityReference.from_dict({'version':1,'kind':'Port','scope':{'host_asset':'asset:sha256:'+'f'*64},
        'key':{'key':'eno1'},'generation':'g1'})
    await s.sessions.persist_turn(s.thread,'Remember port','Port.',context_state={},entity_references={ref.token:'g1'})
    job = await freeze(s)
    await s.manager.process_segment_archive(job)
    topology = SimpleNamespace(resolve_history_reference=AsyncMock(return_value={
        'status':'ambiguous','generation':'g2','historical':True,'candidates':[{'reference':'x'*10000}]*20}))
    read = build_conversation_segment_tools(s.store,s.sessions,s.passports,s.settings,topology)[1].coroutine
    runtime = SimpleNamespace(context=AgentRuntimeContext('telegram','42',s.thread.rsplit(':',1)[-1],s.thread))
    encoded = await read(chunk_id=job['chunk_id'],view='passport',max_tokens=1600,runtime=runtime)
    assert len(encoded)<=1600*s.settings.chars_per_token
    page = json.loads(encoded)
    row = page['topology_references'][0]
    assert row['reference']==ref.token and row['entity_reference']==ref.as_dict()
    assert row['resolution']=={'status':'ambiguous','generation':'g2','historical':True,
                               'details_omitted':True,'candidate_count':20}
    assert page['complete'] is True and page['topology_reference_coverage']['total']==1
    too_small = json.loads(await read(chunk_id=job['chunk_id'],view='passport',max_tokens=256,runtime=runtime))
    assert 'error' in too_small  # No success may silently drop the only retained ref.


def host_graph(serial, *, generation, asset_digit="1", name="worker"):
    asset = "asset:sha256:" + asset_digit * 64
    snapshot = from_mapping(Snapshot, {"hosts": {asset: {"asset": asset, "name": name,
        "identity_anchor": "serial", "platform": "linux", "machine_type": "virtual",
        "device_type": "server", "criticality": "normal", "hardware": {"server": {"serial": serial}}}}})
    reindex(snapshot, generation=generation)
    return snapshot


@pytest.mark.parametrize('selector', ['worker', 'WORKER.', 'worker.example', '192.0.2.4'])
async def test_public_host_lookup_uses_the_same_locator_namespace_as_source_resolution(settings, selector):
    snapshot = host_graph('serial', generation='g1')
    host = next(iter(snapshot.hosts.values()))
    host.aliases = ['worker.example']
    host.checkmk_address = '192.0.2.4'
    reindex(snapshot, generation='g1')
    infra = service(settings, snapshot, default_declaration())
    source = await infra.repository.resolve_host_identity(selector)
    assert source['status'] == 'verified'
    result = await infra.query('CALL topology.resolveIdentity($selector,{kind:"Host"}) '
        'YIELD row RETURN row.status AS status,row.canonical_name AS host,row.reference AS reference',
        parameters={'selector': selector}, scope='host-locator')
    row = result['rows'][0]
    assert row['status'] == 'verified' and row['host'] == source['canonical_name']
    direct = await infra.resolve_identity(selector, kind='Host')
    assert row['reference'] == direct['reference']
    assert snapshot.indexes.entities.lookup(selector, kind='Host') == [('hosts', 0)]
    assert 'locators' not in direct  # An entity lookup never grants a transport target.


async def test_host_default_namespace_preserves_ambiguity_and_explicit_namespace_scope(settings):
    snapshot = host_graph('one', generation='g1')
    second = host_graph('two', generation='g1', asset_digit='2', name='other')
    snapshot.hosts.update(second.hosts)
    for host in snapshot.hosts.values():
        host.aliases = ['shared']
    reindex(snapshot, generation='g1')
    infra = service(settings, snapshot, default_declaration())
    result = await infra.query('CALL topology.resolveIdentity("shared",{kind:"Host"}) '
        'YIELD row RETURN row.status AS status,size(row.candidates) AS candidates', scope='ambiguous')
    assert result['rows'] == [{'status': 'ambiguous', 'candidates': 2}]
    assert (await infra.repository.resolve_entity_identity('worker', kind='Host', namespace='name'))[
        'status'] == 'not_found'  # Explicit namespaces are not replaced by a fallback.
    assert (await infra.repository.resolve_entity_identity('worker', kind='Host',
        scope={'organization_id': 'another-organization'}))['status'] == 'not_found'


@pytest.mark.asyncio
async def test_host_history_uses_captured_hardware_and_never_rebinds_old_prose(settings):
    declaration = default_declaration()
    original = host_graph("original-serial", generation="g1")
    infra = service(settings, original, declaration)
    preview = await infra.query("MATCH (h:Host) RETURN h.name AS host", scope="turn")
    full = infra.result(preview["result_ref"], scope="turn")
    token = next(iter(full["entity_references"]))
    assert full["entity_locators"][token]["serial"] == "original-serial"
    s = await system()
    replacement = host_graph("replacement-serial", generation="g2", asset_digit="2")
    s.manager.topology = repository(replacement, declaration, generation="g2")
    await s.sessions.persist_turn(s.thread, "Describe worker", "worker is a virtual machine", context_state={},
        entity_references=full["entity_references"], entity_locators=full["entity_locators"])
    refs = await s.manager._topology_refs(await s.sessions.load_records(s.thread))
    captured = next(ref for ref in refs if ref.entity_reference)
    assert captured.locators["serial"] == "original-serial"
    assert (await s.manager.topology.resolve_history_reference(captured.model_dump()))["status"] == "not_found"
    weak = next(ref for ref in refs if not ref.entity_reference)
    assert not weak.locators.get("serial") and not weak.graph_generation
    assert (await s.manager.topology.resolve_history_reference(weak.model_dump()))["status"] == "unverified"
    same_machine = host_graph("original-serial", generation="g2", asset_digit="2", name="renamed")
    resolved = await repository(same_machine, declaration, generation="g2").resolve_history_reference(captured.model_dump())
    assert resolved["status"] == "verified" and resolved["canonical_name"] == "renamed"


@pytest.mark.asyncio
async def test_archiving_stored_ids_does_not_require_a_ready_topology():
    s = await system()
    s.manager.topology = None
    exact = EntityReference("FixtureObject", (("cluster", "a"),), (("uid", "uid"),))
    await s.sessions.persist_turn(s.thread, "Inspect", "Result", context_state={}, entity_references={exact.token: "g1"})
    references = await s.manager._topology_refs(await s.sessions.load_records(s.thread))
    assert len(references) == 1 and references[0].entity_reference == exact.as_dict()


@pytest.mark.asyncio
async def test_weak_history_cannot_bind_to_an_equally_named_replacement():
    old, declaration = graph({"slot": {"cluster": "a", "name": "worker"}})
    exact = old.indexes.entities.by_address[("objects", 0)]
    reference = TopologyReference(reference=exact.token, entity_kind=exact.kind,
        graph_generation="g1", entity_reference=exact.as_dict())
    new, _ = graph({"slot": {"cluster": "a", "name": "worker"}}, generation="g2")
    result = await repository(new, declaration, generation="g2").resolve_history_reference(reference.model_dump())
    assert result["status"] == "unverified"


@pytest.mark.asyncio
async def test_all_conversation_reset_preserves_shared_db_and_unknown_queue_jobs(settings):
    from scripts.reset_conversation_memory import collect_all_reset_keys, collect_queue_reset, apply_queue_reset
    from nerdush.memory.outbox import PersistenceOutbox, OutboxJob
    sessions, vectors, memory = FakeRedis(decode_responses=True), FakeRedis(), FakeRedis()
    clients = SimpleNamespace(sessions=sessions, vectors=vectors, memory=memory)
    thread = "telegram:1:0:42:session"
    await sessions.hset("nerdush:session:" + thread + ":meta", mapping={"schema_version": "v2"})
    await sessions.hset("nerdush:conversation:telegram:1:0:42:persona", mapping={"style": "neutral"})
    await sessions.hset("nerdush:conversation-segment:v2:old", mapping={"passport_json": json.dumps({"thread_id": thread})})
    await vectors.hset("nerdush:conversation-segment:v2:search:old", mapping={"passport_json": json.dumps({"thread_id": thread})})
    await sessions.set(settings.agent.topology2_query.session_result_key_prefix + "old", "selection")
    await sessions.set("nerdush:semantic-cache:unrelated", "keep")
    await vectors.set("nerdush:topology:unrelated", "keep")
    outbox = PersistenceOutbox(sessions, done_ttl_seconds=60)
    async with sessions.pipeline(transaction=True) as pipe:
        outbox.enqueue(pipe, OutboxJob("segment-archive:old", "segment_archive", {"thread_id": thread}))
        outbox.enqueue(pipe, OutboxJob("refresh:other", "infrastructure_refresh", {}))
        await pipe.execute()
    await sessions.set(outbox._done_key("segment-archive:old") + ":lease", "old-worker")
    threads, plan = await collect_all_reset_keys(clients, settings)
    queue = await collect_queue_reset(sessions, threads=threads, all_conversations=True)
    assert thread in threads and len(queue["streams"][outbox.STREAM_KEY]) == 1
    await apply_queue_reset(sessions, queue)
    for name, keys in plan.items():
        if keys:
            await getattr(clients, name).delete(*keys)
    assert await sessions.get("nerdush:semantic-cache:unrelated") == "keep"
    assert await vectors.get("nerdush:topology:unrelated") == b"keep"
    assert await sessions.hget("nerdush:conversation:telegram:1:0:42:persona", "style") == "neutral"
    remaining = await sessions.xrange(outbox.STREAM_KEY)
    assert len(remaining) == 1 and remaining[0][1]["job_id"] == "refresh:other"
    assert not await sessions.exists(outbox._done_key("segment-archive:old") + ":lease")


def test_message_refs_reject_inconsistent_generations_and_identifier_types():
    weak = EntityReference("FixtureObject", (), (("uid", "one"),), "g1")
    with pytest.raises(ValidationError):
        SessionMessageRecord(id="message", seq=1, role="assistant", content="answer", entity_references={weak.token: "g2"})
    assert SessionMessageRecord(id="message", seq=1, role="assistant", content="answer",
        entity_references={weak.token: "g1"}).entity_references == {weak.token: "g1"}

