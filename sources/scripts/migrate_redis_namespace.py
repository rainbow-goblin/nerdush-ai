#!/usr/bin/env python3
"""One-time Redis namespace migration for an application rename.

The command is intentionally generic: the source namespace is supplied by the
operator and is never used by the runtime after the migration. It renames
matching keys in every configured database and removes matching RediSearch
indexes without deleting their HASH documents. The renamed application will
recreate those indexes with its new prefixes when the corresponding stores are
initialised.
"""

from __future__ import annotations

import argparse
import asyncio
import json

import redis.asyncio as redis
from redis.exceptions import ResponseError

from nerdush.config import load_settings


# Produce text for this module's workflow.
def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


# Produce keys for this module's workflow.
async def _keys(client: redis.Redis, prefix: str) -> list[str]:
    keys = [
        _text(key)
        async for key in client.scan_iter(match=f"{prefix}*", count=500)
    ]
    return sorted(keys)


# Produce indexes for this module's workflow.
async def _indexes(client: redis.Redis, prefix: str) -> list[str]:
    try:
        values = await client.execute_command("FT._LIST")
    except ResponseError as exc:
        raise RuntimeError("RediSearch is required for index migration") from exc
    return sorted(
        name for name in (_text(value) for value in values) if name.startswith(prefix)
    )


# Run the requested value.
async def _run(config_path: str, source: str, target: str, confirm: bool) -> int:
    if not source or not target or source == target:
        raise SystemExit("Source and target namespaces must be non-empty and different")
    if not source.endswith(":") or not target.endswith(":"):
        raise SystemExit("Source and target namespaces must end with ':'")

    settings = load_settings(config_path)
    db_numbers = {
        "runtime": settings.redis.runtime_db,
        "session": settings.redis.session_db,
        "memory": settings.redis.memory_db,
        "vector": settings.redis.vector_db,
        "checkpoint": settings.redis.checkpoint_db,
    }
    unique_dbs = sorted(set(db_numbers.values()))
    clients = {
        db: redis.from_url(
            settings.redis.url,
            db=db,
            decode_responses=False,
        )
        for db in unique_dbs
    }

    try:
        for client in clients.values():
            await client.ping()

        key_plan: dict[int, list[tuple[str, str]]] = {}
        for db, client in clients.items():
            source_keys = await _keys(client, source)
            pairs = [(key, target + key[len(source) :]) for key in source_keys]
            collisions = [new for _, new in pairs if await client.exists(new)]
            if collisions:
                raise SystemExit(
                    f"Refusing migration: target keys already exist in DB {db}: "
                    + json.dumps(collisions[:20], ensure_ascii=False)
                )
            key_plan[db] = pairs

        vector_client = clients[settings.redis.vector_db]
        index_source = "idx:" + source
        index_target = "idx:" + target
        source_indexes = await _indexes(vector_client, index_source)
        target_indexes = set(await _indexes(vector_client, index_target))
        index_collisions = [
            index_target + name[len(index_source) :]
            for name in source_indexes
            if index_target + name[len(index_source) :] in target_indexes
        ]
        if index_collisions:
            raise SystemExit(
                "Refusing migration: target indexes already exist: "
                + json.dumps(index_collisions, ensure_ascii=False)
            )

        plan = {
            "source_namespace": source,
            "target_namespace": target,
            "keys": {str(db): len(pairs) for db, pairs in key_plan.items()},
            "indexes_to_drop": source_indexes,
            "index_documents_preserved": True,
        }
        if not confirm:
            print(json.dumps({"mode": "dry-run", **plan}, ensure_ascii=False, indent=2))
            return 0

        renamed = 0
        for db, pairs in key_plan.items():
            client = clients[db]
            for old, new in pairs:
                if not await client.renamenx(old, new):
                    raise RuntimeError(f"Unable to rename {old!r} in DB {db}")
                renamed += 1

        dropped_indexes: list[str] = []
        for name in source_indexes:
            await vector_client.execute_command("FT.DROPINDEX", name)
            dropped_indexes.append(name)

        print(
            json.dumps(
                {
                    **plan,
                    "mode": "applied",
                    "renamed_keys": renamed,
                    "dropped_indexes": dropped_indexes,
                    "next_step": "Start the renamed application so it recreates indexes over preserved HASH documents.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    finally:
        await asyncio.gather(*(client.aclose() for client in clients.values()))


# Run the command-line entry point for this module.
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.yml")
    parser.add_argument("--source", required=True, help="Current Redis namespace, including trailing ':'")
    parser.add_argument("--target", required=True, help="New Redis namespace, including trailing ':'")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Apply the migration; without this flag only a plan is printed",
    )
    args = parser.parse_args()
    return asyncio.run(_run(args.config, args.source, args.target, args.confirm))


if __name__ == "__main__":
    raise SystemExit(main())
