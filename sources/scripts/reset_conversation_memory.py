"""Scoped conversation reset; inspection is the default, never FLUSHDB."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from nerdush.config import load_settings
from nerdush.memory import RedisClients, build_conversation_checkpointer
from nerdush.memory.sessions import SessionRepository
from nerdush.memory.outbox import PersistenceOutbox
from nerdush.memory.turn_receipts import TurnReceiptRepository
from redis.exceptions import ResponseError


CONVERSATION_JOBS = {"segment_archive", "segment_extract", "session_finalize", "passport_index"}
JOB_PREFIXES = ("segment-archive:", "segment-extract:", "session-finalize:", "passport-index:")


def text(value):
    return value.decode() if isinstance(value, bytes) else str(value)


async def prefix_keys(redis, prefix):
    """Escape configured prefixes and verify ownership after Redis matching."""
    escaped = "".join("\\" + c if c in "\\*?[]" else c for c in prefix)
    async for key in redis.scan_iter(match=escaped + "*"):
        key = text(key)
        if key.startswith(prefix):
            yield key


async def collect_reset_keys(clients, settings, conversation_id):
    """Use the session catalogue and passport ownership; unrelated keys are excluded."""
    if any(c in conversation_id for c in "*?[]\\"):
        raise ValueError("conversation_id must not contain Redis glob operators")
    sessions = clients.sessions
    catalog = SessionRepository._catalog_key(conversation_id)
    threads = set(await sessions.zrange(catalog, 0, -1))
    active = await sessions.get(SessionRepository._active_key(conversation_id))
    if active:
        threads.add(active)
    threads = sorted(t for t in threads if t.rsplit(":", 1)[0] == conversation_id)
    plan = {
        "sessions": {
            catalog,
            SessionRepository._active_key(conversation_id),
            f"nerdush:l2-profile:{conversation_id}",
        },
        "memory": set(),
        "vectors": set(),
    }
    for thread in threads:
        async for key in sessions.scan_iter(match=f"nerdush:session:{thread}:*"):
            plan["sessions"].add(key)
        digest = hashlib.sha256(thread.encode()).hexdigest()
        plan["memory"].add(f"nerdush:investigation-workspace:v1:{digest}")
        plan["sessions"].add(f"nerdush:investigation-workspace:v1:{digest}")
        sid = thread.rsplit(":", 1)[-1]
        for version in ("v2", "v3"):
            plan["sessions"].add("nerdush:session-segments:" + version + ":" + hashlib.sha256(sid.encode()).hexdigest())
        query = getattr(settings.agent, "topology2_query", None)
        if query is not None:
            plan["sessions"].add(query.session_result_key_prefix + digest)
    for thread, request in await _requests(sessions, threads):
        plan["sessions"].add(SessionRepository._request_key(thread, request))
    options = settings.agent.conversation_segments
    prefixes = (
        f"nerdush:{options.key_namespace}:",
        f"nerdush:{options.session_passport.key_namespace}:",
    )
    for name in ("sessions", "vectors"):
        redis = getattr(clients, name)
        for prefix in prefixes:
            async for key in redis.scan_iter(match=prefix + "*"):
                try:
                    raw = await redis.hget(key, "passport_json")
                    passport = json.loads(raw) if raw else {}
                except (ValueError, TypeError):
                    continue
                owner = (
                    passport.get("conversation_id")
                    or passport.get("thread_id", "").rsplit(":", 1)[0]
                )
                if owner == conversation_id:
                    plan[name].add(key)
    return threads, {name: sorted(keys) for name, keys in plan.items()}


async def collect_all_reset_keys(clients, settings):
    """Enumerate conversation-owned categories across shared DBs, not whole DBs."""
    sessions = clients.sessions
    plan = {"sessions": set(), "memory": set(), "vectors": set()}
    threads = set()
    async for key in prefix_keys(sessions, "nerdush:session:"):
        plan["sessions"].add(key)
        if key.endswith((":messages", ":meta")):
            threads.add(key[len("nerdush:session:"):].rsplit(":", 1)[0])
    async for key in prefix_keys(sessions, "nerdush:conversation:"):
        if key.endswith((":active", ":sessions", ":creation-lock")):
            plan["sessions"].add(key)
            if key.endswith(":active"):
                thread = await sessions.get(key)
                if thread:
                    threads.add(text(thread))
            elif key.endswith(":sessions"):
                threads.update(map(text, await sessions.zrange(key, 0, -1)))
    options = settings.agent.conversation_segments
    archive_prefixes = [f"nerdush:{namespace}:{version}:"
                        for namespace in (options.key_namespace, options.session_passport.key_namespace)
                        for version in ("v2", "v3")]
    for name in ("sessions", "vectors"):
        redis = getattr(clients, name)
        for prefix in archive_prefixes:
            async for key in prefix_keys(redis, prefix):
                plan[name].add(key)
                if text(await redis.type(key)) != "hash":
                    continue
                raw = await redis.hget(key, "passport_json")
                try:
                    passport = json.loads(raw) if raw else {}
                except (ValueError, TypeError):
                    passport = {}
                if isinstance(passport, dict) and passport.get("thread_id"):
                    threads.add(passport["thread_id"])
    session_prefixes = ["nerdush:session-request:v2:", "nerdush:l2-profile:", "nerdush:session-segments:v2:",
                       "nerdush:session-segments:v3:", TurnReceiptRepository.KEY_PREFIX + ":",
                       settings.agent.topology2_query.session_result_key_prefix]
    for prefix in session_prefixes:
        async for key in prefix_keys(sessions, prefix):
            plan["sessions"].add(key)
    # Retired workspaces remain conversation data; unrelated infrastructure
    # caches, response-base metadata and persona preferences stay outside scope.
    for name in ("sessions", "memory"):
        async for key in prefix_keys(getattr(clients, name), "nerdush:investigation-workspace:v1:"):
            plan[name].add(key)
    return sorted(threads), {name: sorted(keys) for name, keys in plan.items()}


async def collect_queue_reset(redis, *, threads, all_conversations=False):
    """Select known conversation jobs; preserve unknown/nonconversation jobs."""
    result = {"streams": {}, "keys": set(), "attempts": set()}
    for stream in (PersistenceOutbox.STREAM_KEY, PersistenceOutbox.DEAD_STREAM_KEY):
        cursor = "-"
        selected = []
        while True:
            rows = await redis.xrange(stream, min=cursor, max="+", count=128)
            if not rows:
                break
            for stream_id, raw in rows:
                fields = {text(k): text(v) for k, v in raw.items()}
                try:
                    job = PersistenceOutbox.decode(text(stream_id), fields)
                except (ValueError, TypeError):
                    continue
                if job.kind not in CONVERSATION_JOBS or not (all_conversations or job.payload.get("thread_id") in threads):
                    continue
                selected.append(text(stream_id))
                result["keys"].update((PersistenceOutbox._done_key(job.job_id), PersistenceOutbox._done_key(job.job_id) + ":lease"))
                result["attempts"].add(job.job_id)
            cursor = "(" + text(rows[-1][0])
        result["streams"][stream] = selected
    if all_conversations:
        # Retire completed/leased markers only for the explicit conversation
        # job families. Other consumers may use the same outbox namespace.
        for job_prefix in JOB_PREFIXES:
            async for key in prefix_keys(redis, PersistenceOutbox._done_key(job_prefix)):
                result["keys"].add(key)
        result["attempts"].update(text(job_id) for job_id in await redis.hkeys(PersistenceOutbox.ATTEMPTS_KEY)
                                  if text(job_id).startswith(JOB_PREFIXES))
    return {"streams": result["streams"], "keys": sorted(result["keys"]), "attempts": sorted(result["attempts"])}


async def apply_queue_reset(redis, plan):
    """Acknowledge and remove selected jobs before deleting their source data."""
    for stream, ids in plan["streams"].items():
        for offset in range(0, len(ids), 100):
            batch = ids[offset:offset + 100]
            if stream == PersistenceOutbox.STREAM_KEY:
                try:
                    await redis.xack(stream, PersistenceOutbox.GROUP, *batch)
                except ResponseError as exc:
                    if "NOGROUP" not in str(exc):
                        raise
            await redis.xdel(stream, *batch)
    for offset in range(0, len(plan["attempts"]), 100):
        await redis.hdel(PersistenceOutbox.ATTEMPTS_KEY, *plan["attempts"][offset:offset + 100])
    for offset in range(0, len(plan["keys"]), 100):
        await redis.delete(*plan["keys"][offset:offset + 100])


async def _requests(redis, threads):
    requests = set()
    for thread in threads:
        for raw in await redis.lrange(SessionRepository._key(thread), 0, -1):
            try:
                value = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if isinstance(value, dict) and value.get("request_id"):
                requests.add((thread, value["request_id"]))
    return requests


async def run(args):
    settings = load_settings(args.config)
    clients = RedisClients.build(settings.redis)
    try:
        if args.apply and not args.writers_stopped:
            raise ValueError("Stop application intake and all writers/workers before --apply; pass --writers-stopped")
        all_conversations = getattr(args, "all_conversations", False)
        if all_conversations:
            threads, plan = await collect_all_reset_keys(clients, settings)
        else:
            threads, plan = await collect_reset_keys(clients, settings, args.conversation_id)
        queue = await collect_queue_reset(clients.sessions, threads=threads, all_conversations=all_conversations)
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry-run",
                    "conversation_id": "all" if all_conversations else args.conversation_id,
                    "checkpoint_threads": threads,
                    "key_counts": {name: len(keys) for name, keys in plan.items()},
                    "queue_entries": {name: len(ids) for name, ids in queue["streams"].items()},
                },
                ensure_ascii=False,
            )
        )
        if not args.apply:
            return
        await apply_queue_reset(clients.sessions, queue)
        # Delete checkpoints first so a failure leaves the catalogue available for retry.
        if threads:
            saver = build_conversation_checkpointer(
                clients.checkpoints, settings.agent.conversation_segments
            )
            await saver.asetup()
            for thread in threads:
                await saver.adelete_thread(thread)
        for name, keys in plan.items():
            redis = getattr(clients, name)
            for offset in range(0, len(keys), 100):
                await redis.delete(*keys[offset : offset + 100])
        print("conversation_reset_complete")
    finally:
        await clients.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--conversation-id")
    scope.add_argument("--all", dest="all_conversations", action="store_true")
    parser.add_argument("--writers-stopped", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
