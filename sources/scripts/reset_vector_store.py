#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json

from redis.exceptions import ResponseError

from nerdush.config import load_settings
from nerdush.memory import IncidentMemory, RedisClients
from nerdush.models import EmbeddingRegistry


NERDUSH_INDEX_PREFIXES = ("idx:nerdush:", "idx:sb:")
NERDUSH_KEY_PATTERNS = ("nerdush:*", "sb:*")


# Produce text for this module's workflow.
def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


# Produce reset nerdush vector state for this module's workflow.
async def _reset_nerdush_vector_state(redis: RedisClients) -> dict[str, object]:
    dropped_indexes: list[str] = []
    raw_indexes = await redis.vectors.execute_command("FT._LIST")
    for raw in raw_indexes:
        name = _text(raw)
        if not name.startswith(NERDUSH_INDEX_PREFIXES):
            continue
        try:
            await redis.vectors.execute_command("FT.DROPINDEX", name, "DD")
        except ResponseError:
            # A concurrent cleanup may have removed it after FT._LIST.
            continue
        dropped_indexes.append(name)

    deleted_keys = 0
    for pattern in NERDUSH_KEY_PATTERNS:
        batch: list[object] = []
        async for key in redis.vectors.scan_iter(match=pattern, count=500):
            batch.append(key)
            if len(batch) >= 500:
                deleted_keys += int(await redis.vectors.delete(*batch))
                batch.clear()
        if batch:
            deleted_keys += int(await redis.vectors.delete(*batch))

    return {
        "dropped_indexes": sorted(dropped_indexes),
        "deleted_keys": deleted_keys,
    }


# Run the requested value.
async def _run(config_path: str, *, confirm: bool, reindex_incidents: bool) -> int:
    if not confirm:
        raise SystemExit(
            "Refusing to modify Redis without --confirm. This command removes only "
            "Nerdush-owned vector indexes/keys in the configured vector DB."
        )

    settings = load_settings(config_path)
    dbs = {
        "runtime": settings.redis.runtime_db,
        "session": settings.redis.session_db,
        "memory": settings.redis.memory_db,
        "vector": settings.redis.vector_db,
    }
    if dbs["vector"] in {dbs["runtime"], dbs["session"], dbs["memory"]}:
        raise SystemExit(
            "Refusing vector reset because redis.vector_db is shared with a "
            "non-vector Nerdush database: " + json.dumps(dbs, sort_keys=True)
        )

    redis = RedisClients.build(settings.redis)
    try:
        await redis.ping()
        reset = await _reset_nerdush_vector_state(redis)
        result: dict[str, object] = {
            "status": "nerdush_vector_state_reset",
            "vector_db": settings.redis.vector_db,
            "runtime_db": settings.redis.runtime_db,
            "session_db": settings.redis.session_db,
            "memory_db": settings.redis.memory_db,
            "canonical_incidents_preserved": True,
            **reset,
        }

        if reindex_incidents:
            embeddings = EmbeddingRegistry(
                settings.llm.connections,
                settings.llm.models,
                settings.llm.embeddings,
            )
            incidents = IncidentMemory(redis.memory, redis.vectors, embeddings)
            result["incident_reindex"] = await incidents.reindex_confirmed_from_canonical()

        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    finally:
        await redis.close()


# Run the command-line entry point for this module.
def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Reset Nerdush-owned state in the configured Redis vector DB for an "
            "embedding-space migration. Runtime/session/memory DBs and unrelated "
            "vector-DB keys are not deleted."
        )
    )
    parser.add_argument("--config", default="config.yml")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Required acknowledgement that Nerdush vector indexes/keys will be deleted.",
    )
    parser.add_argument(
        "--reindex-incidents",
        action="store_true",
        help=(
            "After the reset, rebuild confirmed-incident vectors from canonical "
            "Redis DB3 records using the currently configured embedding model."
        ),
    )
    args = parser.parse_args()
    return asyncio.run(
        _run(
            args.config,
            confirm=args.confirm,
            reindex_incidents=args.reindex_incidents,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
