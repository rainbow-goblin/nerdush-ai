import asyncio
import json
from types import SimpleNamespace

from nerdush.memory.outbox import OutboxJob, PersistenceOutbox
from nerdush.memory.sessions import SessionRepository
from nerdush.memory.turn_receipts import (
    EvidenceReceiptRef,
    TurnReceiptDraft,
    TurnReceiptRepository,
)


class _Pipeline:
    # Initialize _Pipeline from the supplied settings and collaborators.
    def __init__(self, redis) -> None:
        self.redis = redis
        self.operations = []

    # Asynchronously enter the managed context and return its active resource.
    async def __aenter__(self):
        return self

    # Asynchronously leave the managed context and release its resource.
    async def __aexit__(self, *args):
        return False

    # Set up the test scenario for getattr.
    def __getattr__(self, name):
        # Set up the test scenario for queue.
        def queue(*args, **kwargs):
            self.operations.append((name, args, kwargs))
            return self

        return queue

    # Execute the requested value.
    async def execute(self):
        results = []
        for name, args, kwargs in self.operations:
            results.append(await getattr(self.redis, name)(*args, **kwargs))
        return results


class _Redis:
    # Initialize _Redis from the supplied settings and collaborators.
    def __init__(self, active_key: str, meta_key: str, thread_id: str) -> None:
        self.values = {active_key: thread_id}
        self.hashes = {meta_key: {"state": "active"}}

    # Set up the test scenario for pipeline.
    def pipeline(self, *, transaction: bool):
        return _Pipeline(self)

    # Retrieve the requested value.
    async def get(self, key):
        return self.values.get(key)

    # Set up the test scenario for exists.
    async def exists(self, key):
        return int(key in self.values or key in self.hashes)

    # Set up the test scenario for hset.
    async def hset(self, key, *, mapping):
        self.hashes.setdefault(key, {}).update(mapping)

    # Set up the test scenario for expire.
    async def expire(self, key, seconds):
        return int(key in self.values or key in self.hashes)

    # Delete the requested value.
    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
            self.hashes.pop(key, None)


class _MessageRedis:
    # Initialize _MessageRedis from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.values = {}
        self.lists = {}
        self.hashes = {}
        self.streams = {}

    # Set up the test scenario for pipeline.
    def pipeline(self, *, transaction: bool):
        return _Pipeline(self)

    # Set up the test scenario for lrange.
    async def lrange(self, key, start, end):
        values = self.lists.get(key, [])
        if end == -1:
            return values[start:]
        return values[start : end + 1]

    # Retrieve the requested value.
    async def get(self, key):
        return self.values.get(key)

    # Set the requested value.
    async def set(self, key, value, **_kwargs):
        self.values[key] = value
        return True

    # Set up the test scenario for rpush.
    async def rpush(self, key, *values):
        self.lists.setdefault(key, []).extend(values)

    # Set up the test scenario for llen.
    async def llen(self, key):
        return len(self.lists.get(key, []))

    # Set up the test scenario for hgetall.
    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    # Set up the test scenario for xadd.
    async def xadd(self, key, fields):
        stream_id = f"{len(self.streams.get(key, [])) + 1}-0"
        self.streams.setdefault(key, []).append((stream_id, dict(fields)))
        return stream_id

    # Set up the test scenario for expire.
    async def expire(self, key, seconds):
        return 1

    # Set up the test scenario for hset.
    async def hset(self, key, *args, mapping=None):
        target = self.hashes.setdefault(key, {})
        if mapping:
            target.update(mapping)
        elif len(args) == 2:
            target[args[0]] = args[1]

    # Set up the test scenario for hsetnx.
    async def hsetnx(self, key, field, value):
        target = self.hashes.setdefault(key, {})
        if field in target:
            return 0
        target[field] = value
        return 1

    # Set up the test scenario for hget.
    async def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    # Set up the test scenario for hdel.
    async def hdel(self, key, field):
        self.hashes.get(key, {}).pop(field, None)

    # Set up the test scenario for hvals.
    async def hvals(self, key):
        return list(self.hashes.get(key, {}).values())

    # Set up the test scenario for hlen.
    async def hlen(self, key):
        return len(self.hashes.get(key, {}))

    # Set up the test scenario for hincrby.
    async def hincrby(self, key, field, amount):
        target = self.hashes.setdefault(key, {})
        target[field] = str(int(target.get(field, 0)) + amount)


# Regression case: end thread keeps history metadata and removes active pointer.
def test_end_thread_keeps_history_metadata_and_removes_active_pointer() -> None:
    conversation_id = "telegram:1:0:2"
    thread_id = f"{conversation_id}:session-123"
    active_key = SessionRepository._active_key(conversation_id)
    meta_key = SessionRepository._meta_key(thread_id)
    redis = _Redis(active_key, meta_key, thread_id)
    repository = SessionRepository(
        redis,
        ttl_seconds=3600,
        lifecycle=SimpleNamespace(),
    )

    ended_thread = asyncio.run(repository.end_thread(conversation_id))

    assert ended_thread == thread_id
    assert active_key not in redis.values
    assert redis.hashes[meta_key]["state"] == "ended"
    assert asyncio.run(repository.current_thread(conversation_id)) is None


# Regression case: message records add ids and keep legacy history compatible.
def test_message_records_add_ids_and_keep_legacy_history_compatible() -> None:
    redis = _MessageRedis()
    repository = SessionRepository(
        redis,
        ttl_seconds=3600,
        lifecycle=SimpleNamespace(),
    )
    key = repository._key("thread-1")
    redis.lists[key] = [json.dumps({"role": "user", "content": "legacy message"})]

    asyncio.run(repository.append_turn("thread-1", "новое", "תשובה"))
    records = asyncio.run(repository.load_records("thread-1"))

    assert [record.seq for record in records] == [1, 2, 3]
    assert records[0].id == "legacy-1"
    assert records[1].id.startswith("msg-")
    assert records[2].id.startswith("msg-")
    assert records[1].role == "user"
    assert records[2].role == "assistant"
    assert records[2].content == "תשובה"


# Regression case: record llm usage persists delegation breakdown.
def test_record_llm_usage_persists_delegation_breakdown() -> None:
    redis = _MessageRedis()
    repository = SessionRepository(
        redis,
        ttl_seconds=3600,
        lifecycle=SimpleNamespace(),
    )
    thread_id = "thread-usage"

    asyncio.run(
        repository.record_llm_usage(
            thread_id,
            {
                "calls": 2,
                "prompt_tokens": 120,
                "cached_prompt_tokens": 20,
                "cache_write_prompt_tokens": 10,
                "cache_write_measured_calls": 1,
                "last_cache_write_prompt_tokens": 10,
                "http_requests": 3,
                "http_measured_requests": 3,
                "http_body_bytes": 4096,
                "http_full_baseline_requests": 2,
                "http_full_body_bytes": 3072,
                "http_continuation_requests": 1,
                "completion_tokens": 30,
                "total_tokens": 150,
                "stable_prompt_bytes": 1024,
                "dynamic_prompt_bytes": 512,
                "prompt_size_measured_calls": 2,
                "last_stable_prompt_bytes": 512,
                "last_dynamic_prompt_bytes": 256,
                "delegation_usage": {
                    "E3|nemotron-ultra": {
                        "level": "E3",
                        "model": "nemotron-ultra",
                        "calls": 1,
                        "prompt_tokens": 80,
                        "cached_prompt_tokens": 0,
                        "completion_tokens": 20,
                        "total_tokens": 100,
                    }
                },
            },
        )
    )

    meta = redis.hashes[repository._meta_key(thread_id)]
    assert meta["llm_delegation:E3:nemotron-ultra:calls"] == "1"
    assert meta["llm_delegation:E3:nemotron-ultra:total_tokens"] == "100"
    assert meta["llm_stable_prompt_bytes"] == "1024"
    assert meta["llm_cache_write_prompt_tokens"] == "10"
    assert meta["llm_cache_write_measured_calls"] == "1"
    assert meta["llm_last_cache_write_prompt_tokens"] == "10"
    assert meta["llm_http_requests"] == "3"
    assert meta["llm_http_body_bytes"] == "4096"
    assert meta["llm_http_full_baseline_requests"] == "2"
    assert meta["llm_http_full_body_bytes"] == "3072"
    assert meta["llm_http_continuation_requests"] == "1"
    assert meta["llm_dynamic_prompt_bytes"] == "512"
    assert meta["llm_prompt_size_measured_calls"] == "2"
    assert meta["llm_last_stable_prompt_bytes"] == "512"
    assert meta["llm_last_dynamic_prompt_bytes"] == "256"
    assert "E3|nemotron-ultra" in meta["llm_last_delegation_usage"]


# Regression case: persist turn commits transcript context usage and outbox together.
def test_persist_turn_commits_transcript_context_usage_and_outbox_together() -> None:
    redis = _MessageRedis()
    repository = SessionRepository(
        redis,
        ttl_seconds=3600,
        lifecycle=SimpleNamespace(),
    )
    outbox = PersistenceOutbox(redis, done_ttl_seconds=3600)
    job = OutboxJob(
        job_id="derived:thread-atomic",
        kind="derived",
        payload={"thread_id": "thread-atomic"},
    )

    asyncio.run(
        repository.persist_turn(
            "thread-atomic",
            "question",
            "answer",
            context_state={"topic": "stage-7"},
            outbox=outbox,
            outbox_jobs=(job,),
            llm_usage={"calls": 1, "prompt_tokens": 20, "last_model": "luna"},
        )
    )

    records = asyncio.run(repository.load_records("thread-atomic"))
    meta = redis.hashes[repository._meta_key("thread-atomic")]
    queued = redis.streams[PersistenceOutbox.STREAM_KEY][0][1]
    assert [(item.role, item.content) for item in records] == [
        ("user", "question"),
        ("assistant", "answer"),
    ]
    assert json.loads(meta["conversation_state"]) == {"topic": "stage-7"}
    assert meta["llm_calls"] == "1"
    assert meta["llm_prompt_tokens"] == "20"
    assert queued["job_id"] == "derived:thread-atomic"
    assert "question" not in queued["payload"]
    assert "answer" not in queued["payload"]


# Regression case: persist turn atomically creates content free turn receipt.
def test_persist_turn_atomically_creates_content_free_turn_receipt() -> None:
    redis = _MessageRedis()
    receipts = TurnReceiptRepository(
        redis,
        ttl_seconds=3600,
        max_evidence_records=4,
    )
    repository = SessionRepository(
        redis,
        ttl_seconds=3600,
        lifecycle=SimpleNamespace(),
        turn_receipts=receipts,
    )
    draft = TurnReceiptDraft(
        request_id="request-123",
        semantic_catalog_hash="semantic-sha256",
        route={"destination": "infra_evidence"},
        understanding={
            "source": "semantic_cache",
            "cache_entry_id": "cache-456",
        },
        final_response={"model": "gpt-test"},
        evidence=[
            EvidenceReceiptRef(
                evidence_id="ev-1",
                tool="get_junos_interfaces",
                payload_hash="sha256-value",
                status="fresh",
            )
        ],
        answer_sha256="answer-hash",
        channel="telegram",
        input_chat_id=123,
        input_user_id=456,
        input_message_id=789,
    )

    receipt = asyncio.run(
        repository.persist_turn(
            "thread-receipt",
            "secret question",
            "secret answer",
            context_state={},
            turn_receipt=draft,
        )
    )

    assert receipt is not None
    loaded = asyncio.run(receipts.get_by_request_id("request-123"))
    assert loaded == receipt
    assert loaded.understanding["cache_entry_id"] == "cache-456"
    assert loaded.semantic_catalog_hash == "semantic-sha256"
    assert loaded.schema_version == 2
    assert loaded.delivery_status == "pending"
    assert asyncio.run(receipts.get_by_turn_id(loaded.turn_id)) == loaded
    assert (
        asyncio.run(
            receipts.get_by_message_record_id(loaded.assistant_message_record_id)
        )
        == loaded
    )
    assert (
        asyncio.run(receipts.get_by_telegram_message(123, 789)) == loaded
    )
    serialized = redis.values[receipts._receipt_key(receipt.receipt_id)]
    assert "secret question" not in serialized
    assert "secret answer" not in serialized

    records = asyncio.run(repository.load_records("thread-receipt"))
    assert records[0].turn_id == records[1].turn_id == receipt.turn_id
    assert records[0].request_id == records[1].request_id == "request-123"


# Regression case: turn receipt delivery binding is idempotent and addressable.
def test_turn_receipt_delivery_binding_is_idempotent_and_addressable() -> None:
    redis = _MessageRedis()
    receipts = TurnReceiptRepository(redis, ttl_seconds=3600)
    repository = SessionRepository(
        redis,
        ttl_seconds=3600,
        lifecycle=SimpleNamespace(),
        turn_receipts=receipts,
    )
    asyncio.run(
        repository.persist_turn(
            "thread-delivery",
            "question",
            "answer",
            context_state={},
            turn_receipt=TurnReceiptDraft(
                request_id="request-delivery",
                answer_sha256="hash",
            ),
        )
    )

    asyncio.run(
        receipts.bind_delivery(
            "request-delivery",
            chat_id=123,
            output_message_ids=[10, 11],
            status="complete",
        )
    )
    updated = asyncio.run(
        receipts.bind_delivery(
            "request-delivery",
            chat_id=123,
            output_message_ids=[11],
            status="complete",
        )
    )

    assert updated is not None
    assert updated.output_message_ids == [10, 11]
    assert updated.delivery_status == "complete"
    assert asyncio.run(receipts.get_by_telegram_message(123, 10)) == updated

    not_downgraded = asyncio.run(
        receipts.bind_delivery(
            "request-delivery",
            chat_id=123,
            output_message_ids=[10],
            status="partial",
        )
    )
    assert not_downgraded is not None
    assert not_downgraded.delivery_status == "complete"


# Regression case: queue segment archive freezes exact range without raw transcript.
def test_queue_segment_archive_freezes_exact_range_without_raw_transcript() -> None:
    from fakeredis.aioredis import FakeRedis

    async def scenario():
        redis = FakeRedis(decode_responses=True)
        repository = SessionRepository(redis, ttl_seconds=3600, lifecycle=SimpleNamespace(retention_cleanup_enabled=False))
        thread_id = "telegram:1:0:42:sess"
        await redis.hset(repository._meta_key(thread_id), mapping={"session_id":"sess", "epoch":"e", "archived_seq_to":"0", "next_chunk_no":"1"})
        await redis.rpush(repository._key(thread_id), "secret user", "secret answer")
        outbox = PersistenceOutbox(redis, done_ttl_seconds=3600)
        payload = await repository.queue_segment_archive(thread_id, reason="context_budget", outbox=outbox)
        meta = await repository.metadata(thread_id)
        queued = (await redis.xrange(outbox.STREAM_KEY))[0][1]
        assert payload["message_seq_from"] == 1 and payload["message_seq_to"] == 2
        assert payload["schema_version"] == "v3" and payload["epoch"] == "e"
        assert meta["archived_seq_to"] == "0" and meta["next_chunk_no"] == "1"
        assert meta["archive_status"] == "queued" and "segment_state" not in meta
        assert "secret user" not in queued["payload"] and "secret answer" not in queued["payload"]
    asyncio.run(scenario())
