#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json

from nerdush.config import load_settings
from nerdush.memory import IncidentMemory, RedisClients
from nerdush.models import EmbeddingRegistry


# Produce drop noncurrent incident indexes for this module's workflow.
async def _drop_noncurrent_incident_indexes(redis: RedisClients, current: str) -> list[str]:
    raw_indexes = await redis.vectors.execute_command("FT._LIST")
    dropped: list[str] = []
    for raw in raw_indexes:
        name = raw.decode() if isinstance(raw, bytes) else str(raw)
        if not name.startswith("idx:nerdush:incidents:") or name == current:
            continue
        await redis.vectors.execute_command("FT.DROPINDEX", name, "DD")
        dropped.append(name)
    return dropped


# Run the requested value.
async def _run(config_path: str, drop_legacy_indexes: bool) -> int:
    settings = load_settings(config_path)
    redis = RedisClients.build(settings.redis)
    try:
        await redis.ping()
        embeddings = EmbeddingRegistry(
            settings.llm.connections,
            settings.llm.models,
            settings.llm.embeddings,
        )
        incidents = IncidentMemory(redis.memory, redis.vectors, embeddings)
        result = await incidents.reindex_confirmed_from_canonical()
        result["dropped_legacy_indexes"] = []
        if drop_legacy_indexes and int(result["failed"]) == 0:
            result["dropped_legacy_indexes"] = await _drop_noncurrent_incident_indexes(
                redis, str(result["index"])
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if int(result["failed"]) else 0
    finally:
        await redis.close()


# Run the command-line entry point for this module.
def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Rebuild confirmed-incident vectors from canonical Redis DB3 records "
            "using the embedding provider configured in config.yml."
        )
    )
    parser.add_argument("--config", default="config.yml")
    parser.add_argument(
        "--drop-legacy-indexes",
        action="store_true",
        help=(
            "After a failure-free reindex, drop provider-specific Nerdush incident "
            "vector indexes other than the newly configured current index. Canonical "
            "DB3 incident records are never deleted."
        ),
    )
    args = parser.parse_args()
    return asyncio.run(_run(args.config, args.drop_legacy_indexes))


if __name__ == "__main__":
    raise SystemExit(main())
