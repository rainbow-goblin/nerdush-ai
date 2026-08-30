import asyncio
import json
from types import SimpleNamespace

from nerdush.memory.outbox import OutboxJob, PersistenceOutbox
from nerdush.memory.sessions import SessionRepository


class _Pipeline:
    def __init__(self, redis) -> None:
        self.redis = redis
        self.operations = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def __getattr__(self, name):
        def queue(*args, **kwargs):
            self.operations.append((name, args, kwargs))
            return self

        return queue

    async def execute(self):
        results = []
        for name, args, kwargs in self.operations:
            results.append(await getattr(self.redis, name)(*args, **kwargs))
        return results


class _Redis:
    def __init__(self, active_key: str, meta_key: str, thread_id: str) -> None:
        self.values = {active_key: thread_id}
        self.hashes = {meta_key: {"state": "active"}}

    def pipeline(self, *, transaction: bool):
        return _Pipeline(self)

    async def get(self, key):
        return self.values.get(key)

    async def exists(self, key):
        return int(key in self.values or key in self.hashes)

    async def hset(self, key, *, mapping):
        self.hashes.setdefault(key, {}).update(mapping)

    async def expire(self, key, seconds):
        return int(key in self.values or key in self.hashes)

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
            self.hashes.pop(key, None)


class _MessageRedis:
    def __init__(self) -> None:
        self.lists = {}
        self.hashes = {}
        self.streams = {}

    def pipeline(self, *, transaction: bool):
        return _Pipeline(self)

    async def lrange(self, key, start, end):
        values = self.lists.get(key, [])
        if end == -1:
            return values[start:]
        return values[start : end + 1]

    async def rpush(self, key, *values):
        self.lists.setdefault(key, []).extend(values)

    async def llen(self, key):
        return len(self.lists.get(key, []))

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def xadd(self, key, fields):
        stream_id = f"{len(self.streams.get(key, [])) + 1}-0"
        self.streams.setdefault(key, []).append((stream_id, dict(fields)))
        return stream_id

    async def expire(self, key, seconds):
        return 1

    async def hset(self, key, *args, mapping=None):
        target = self.hashes.setdefault(key, {})
        if mapping:
            target.update(mapping)
        elif len(args) == 2:
            target[args[0]] = args[1]

    async def hsetnx(self, key, field, value):
        target = self.hashes.setdefault(key, {})
        if field in target:
            return 0
        target[field] = value
        return 1

    async def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    async def hdel(self, key, field):
        self.hashes.get(key, {}).pop(field, None)

    async def hvals(self, key):
        return list(self.hashes.get(key, {}).values())

    async def hlen(self, key):
        return len(self.hashes.get(key, {}))

    async def hincrby(self, key, field, amount):
        target = self.hashes.setdefault(key, {})
        target[field] = str(int(target.get(field, 0)) + amount)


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
                "completion_tokens": 30,
                "total_tokens": 150,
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
    assert "E3|nemotron-ultra" in meta["llm_last_delegation_usage"]


def test_persist_turn_commits_transcript_context_usage_and_outbox_together() -> None:
    redis = _MessageRedis()
    repository = SessionRepository(
        redis,
        ttl_seconds=3600,
        lifecycle=SimpleNamespace(),
    )
    outbox = PersistenceOutbox(redis, done_ttl_seconds=3600)
    job = OutboxJob(
        job_id="tool-experience:obs-1",
        kind="tool_experience_complete",
        payload={"observation_id": "obs-1", "agent_tools": []},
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
    assert queued["job_id"] == "tool-experience:obs-1"
    assert "question" not in queued["payload"]
    assert "answer" not in queued["payload"]


def test_queue_segment_archive_freezes_exact_range_without_raw_transcript() -> None:
    redis = _MessageRedis()
    repository = SessionRepository(
        redis,
        ttl_seconds=3600,
        lifecycle=SimpleNamespace(),
    )
    thread_id = "telegram:1:0:42:sess"
    redis.hashes[repository._meta_key(thread_id)] = {
        "session_id": "sess",
        "archived_seq_to": "0",
        "next_chunk_no": "1",
    }
    redis.lists[repository._key(thread_id)] = ["secret user", "secret answer"]
    outbox = PersistenceOutbox(redis, done_ttl_seconds=3600)

    payload = asyncio.run(
        repository.queue_segment_archive(
            thread_id,
            reason="context_budget",
            outbox=outbox,
        )
    )

    meta = redis.hashes[repository._meta_key(thread_id)]
    queued = redis.streams[PersistenceOutbox.STREAM_KEY][0][1]
    assert payload == {
        "thread_id": thread_id,
        "message_seq_from": 1,
        "message_seq_to": 2,
        "chunk_no": 1,
        "chunk_id": "sess:0001",
        "reason": "context_budget",
    }
    assert meta["archived_seq_to"] == "2"
    assert meta["next_chunk_no"] == "2"
    assert meta["archive_status"] == "queued"
    assert "secret user" not in queued["payload"]
    assert "secret answer" not in queued["payload"]
