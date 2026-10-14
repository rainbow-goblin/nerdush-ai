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


async def collect_reset_keys(clients, settings, conversation_id):
    """Use the session catalogue and passport ownership; unrelated keys are excluded."""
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
        plan["sessions"].add(
            "nerdush:session-segments:v2:" + hashlib.sha256(sid.encode()).hexdigest()
        )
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


async def _requests(redis, threads):
    requests = set()
    for thread in threads:
        for raw in await redis.lrange(SessionRepository._key(thread), 0, -1):
            value = json.loads(raw)
            if value.get("request_id"):
                requests.add((thread, value["request_id"]))
    return requests


async def run(args):
    settings = load_settings(args.config)
    clients = RedisClients.build(settings.redis)
    try:
        threads, plan = await collect_reset_keys(
            clients, settings, args.conversation_id
        )
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry-run",
                    "conversation_id": args.conversation_id,
                    "checkpoint_threads": threads,
                    "key_counts": {name: len(keys) for name, keys in plan.items()},
                },
                ensure_ascii=False,
            )
        )
        if not args.apply:
            return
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
    parser.add_argument("--conversation-id", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
