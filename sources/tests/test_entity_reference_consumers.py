"""Typed identity survives the real query, selection, transcript and archive paths."""
import json
from types import SimpleNamespace

import pytest
from fakeredis.aioredis import FakeRedis
from pydantic import ValidationError

from nerdush.config import Topology2QuerySettings
from nerdush.infrastructure_query.cypher import CypherRequest
from nerdush.infrastructure_query.engine import InfrastructureQueryService
from nerdush.memory.conversation_segments import SegmentPassport, TopologyReference
from nerdush.memory.selections import SelectionArchive
from nerdush.memory.session_records import SessionMessageRecord
from nerdush.topology2.identity import EntityReference
from nerdush.topology2.query import GraphQueryService
from nerdush.topology2.class_factory import from_mapping, default_declaration
from nerdush.topology2.records import Snapshot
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


def host_graph(serial, *, generation, asset_digit="1", name="worker"):
    asset = "asset:sha256:" + asset_digit * 64
    snapshot = from_mapping(Snapshot, {"hosts": {asset: {"asset": asset, "name": name,
        "identity_anchor": "serial", "platform": "linux", "machine_type": "virtual",
        "device_type": "server", "criticality": "normal", "hardware": {"server": {"serial": serial}}}}})
    reindex(snapshot, generation=generation)
    return snapshot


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
