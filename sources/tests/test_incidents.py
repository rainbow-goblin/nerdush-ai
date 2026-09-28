"""IncidentMemory's correctness lives in a handful of deterministic helpers
(vector byte-packing, RediSearch tag escaping, index naming) plus the shape
of what it writes and queries. Following the convention already used for
other Redis-vector modules in this project (see test_conversation_segments.py),
the pure helpers are tested directly and the async Redis/RediSearch boundary
is exercised through AsyncMock rather than a live RediSearch instance.
"""

from __future__ import annotations

import struct
from unittest.mock import AsyncMock, MagicMock

import pytest
from redis.exceptions import ResponseError

from nerdush.memory.incidents import IncidentMemory, IncidentSearchResult
from nerdush.models.embeddings import EmbeddingDescriptor


# Set up the test scenario for descriptor.
def _descriptor() -> EmbeddingDescriptor:
    return EmbeddingDescriptor(
        profile_name="default",
        provider="openai",
        model="text-embedding-3-small",
        dimensions=4,
        index_version=1,
    )


# Set up the test scenario for memory.
def _memory() -> tuple[IncidentMemory, MagicMock, MagicMock]:
    metadata_redis = MagicMock()
    metadata_redis.set = AsyncMock()
    metadata_redis.get = AsyncMock()

    vector_redis = MagicMock()
    vector_redis.hset = AsyncMock()
    # .ft(name) is synchronous on the real client and returns a command
    # object whose own methods (.info/.create_index/.search) are async.
    # A blanket AsyncMock() on vector_redis would make .ft(name) itself
    # return an unawaited coroutine instead of that object.
    ft = AsyncMock()
    ft.info.side_effect = ResponseError("no such index")
    vector_redis.ft = MagicMock(return_value=ft)

    embeddings = MagicMock()
    embeddings.descriptor.return_value = _descriptor()
    memory = IncidentMemory(metadata_redis, vector_redis, embeddings)
    return memory, metadata_redis, vector_redis


# --- Pure helpers -----------------------------------------------------------


# Regression case: index name and prefix are derived from the descriptor.
def test_index_name_and_prefix_are_derived_from_the_descriptor() -> None:
    descriptor = _descriptor()
    assert IncidentMemory._index_name(descriptor) == (
        "idx:nerdush:incidents:openai_text_embedding_3_small_4_v1"
    )
    assert IncidentMemory._prefix(descriptor) == (
        "nerdush:incident:openai_text_embedding_3_small_4_v1:"
    )


# Regression case: vector bytes round trip as little endian float32.
def test_vector_bytes_round_trip_as_little_endian_float32() -> None:
    packed = IncidentMemory._vector_bytes([1.0, -2.5, 0.0])
    assert packed == struct.pack("<3f", 1.0, -2.5, 0.0)


# Regression case: vector bytes byteswaps on a big endian host.
def test_vector_bytes_byteswaps_on_a_big_endian_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # RediSearch always expects little-endian FLOAT32 bytes on the wire. The
    # code's guard is "if this host is not little-endian, swap once before
    # sending" -- so forcing the guard true on this (little-endian) test
    # machine swaps native little-endian bytes into big-endian, which is the
    # observable effect of the branch actually running, not a claim about
    # what real big-endian hardware would produce natively.
    monkeypatch.setattr("nerdush.memory.incidents.sys.byteorder", "big")
    packed = IncidentMemory._vector_bytes([1.0, -2.5])
    assert packed == struct.pack(">2f", 1.0, -2.5)


# Regression case: escape tag escapes redisearch special characters.
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("plain", "plain"),
        ("node-3", "node\\-3"),
        ("a b", "a\\ b"),
        ("web:api", "web\\:api"),
        ("100%", "100\\%"),
    ],
)
def test_escape_tag_escapes_redisearch_special_characters(
    value: str, expected: str
) -> None:
    # An unescaped hyphen, space, colon, or percent breaks the RediSearch tag
    # query syntax outright rather than just matching too broadly, so a host
    # or service name containing one is a real, not hypothetical, input.
    assert IncidentMemory._escape_tag(value) == expected


# Regression case: text decodes bytes and stringifies other values.
def test_text_decodes_bytes_and_stringifies_other_values() -> None:
    assert IncidentMemory._text(b"node2") == "node2"
    assert IncidentMemory._text("node2") == "node2"
    assert IncidentMemory._text(7) == "7"


# --- Index lifecycle ---------------------------------------------------


# Regression case: ensure index creates once when absent and caches after.
@pytest.mark.asyncio
async def test_ensure_index_creates_once_when_absent_and_caches_after() -> None:
    memory, _metadata, vector_redis = _memory()
    ft = vector_redis.ft.return_value

    await memory._ensure_index(_descriptor())
    await memory._ensure_index(_descriptor())

    assert ft.create_index.await_count == 1


# Regression case: ensure index does not recreate an existing index.
@pytest.mark.asyncio
async def test_ensure_index_does_not_recreate_an_existing_index() -> None:
    memory, _metadata, vector_redis = _memory()
    ft = vector_redis.ft.return_value
    ft.info.side_effect = None
    ft.info.return_value = {"exists": True}

    await memory._ensure_index(_descriptor())

    ft.create_index.assert_not_awaited()


# --- Writing and searching ----------------------------------------------


# Regression case: remember confirmed writes canonical record and vector hash.
@pytest.mark.asyncio
async def test_remember_confirmed_writes_canonical_record_and_vector_hash() -> None:
    memory, metadata_redis, vector_redis = _memory()
    vector_redis.ft.return_value.info.side_effect = None
    vector_redis.ft.return_value.info.return_value = {"exists": True}
    memory.embeddings.embed_document = AsyncMock(return_value=[0.1, 0.2, 0.3, 0.4])

    incident_id = await memory.remember_confirmed(
        problem="disk full", resolution="expanded zpool", host="node2", service="storage"
    )

    assert incident_id
    metadata_key, metadata_value = metadata_redis.set.await_args.args
    assert metadata_key == f"nerdush:incident:{incident_id}"
    assert incident_id in metadata_value
    assert "disk full" in metadata_value

    hash_key, hash_kwargs = vector_redis.hset.await_args
    assert hash_key[0].startswith("nerdush:incident:openai_text_embedding_3_small_4_v1:")
    assert hash_kwargs["mapping"]["host"] == "node2"
    assert hash_kwargs["mapping"]["problem"] == "disk full"


# Regression case: search scopes the query to host and service when given.
@pytest.mark.asyncio
async def test_search_scopes_the_query_to_host_and_service_when_given() -> None:
    memory, _metadata, vector_redis = _memory()
    vector_redis.ft.return_value.info.side_effect = None
    vector_redis.ft.return_value.info.return_value = {"exists": True}
    memory.embeddings.embed_query = AsyncMock(return_value=[0.1, 0.2, 0.3, 0.4])
    vector_redis.ft.return_value.search.return_value = MagicMock(docs=[])

    await memory.search("disk full on node2", host="node2", service="storage")

    query = vector_redis.ft.return_value.search.await_args.args[0]
    assert "@host:{node2}" in query.query_string()
    assert "@service:{storage}" in query.query_string()


# Regression case: search uses match all when no scope given.
@pytest.mark.asyncio
async def test_search_uses_match_all_when_no_scope_given() -> None:
    memory, _metadata, vector_redis = _memory()
    vector_redis.ft.return_value.info.side_effect = None
    vector_redis.ft.return_value.info.return_value = {"exists": True}
    memory.embeddings.embed_query = AsyncMock(return_value=[0.1, 0.2, 0.3, 0.4])
    vector_redis.ft.return_value.search.return_value = MagicMock(docs=[])

    await memory.search("anything")

    query = vector_redis.ft.return_value.search.await_args.args[0]
    assert query.query_string().startswith("(*)")


# Regression case: search maps redisearch documents into results.
@pytest.mark.asyncio
async def test_search_maps_redisearch_documents_into_results() -> None:
    memory, _metadata, vector_redis = _memory()
    vector_redis.ft.return_value.info.side_effect = None
    vector_redis.ft.return_value.info.return_value = {"exists": True}
    memory.embeddings.embed_query = AsyncMock(return_value=[0.1, 0.2, 0.3, 0.4])
    doc = MagicMock(
        incident_id="abc123",
        distance="0.12",
        host=b"node2",
        service=b"storage",
        problem="disk full",
        resolution="expanded zpool",
        confirmed_at="1700000000",
    )
    vector_redis.ft.return_value.search.return_value = MagicMock(docs=[doc])

    results = await memory.search("disk full")

    assert results == [
        IncidentSearchResult(
            incident_id="abc123",
            score=0.12,
            host="node2",
            service="storage",
            problem="disk full",
            resolution="expanded zpool",
            confirmed_at=1700000000,
        )
    ]
