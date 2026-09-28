#!/usr/bin/env python3
"""Remove only obsolete prefetch experience and NETCONF v1 Redis state.

From the application container:
    python sources/scripts/cleanup_legacy_collection_redis.py
    python sources/scripts/cleanup_legacy_collection_redis.py --apply

Run after the new bot version is active, so old workers cannot recreate
tool-experience records. The default run is read-only and reports key counts
and persistent keys without printing values or key names.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

import redis.asyncio as redis

from nerdush.config import load_settings


EXPERIENCE_KEYS = "nerdush:tool-experience:*"
EXPERIENCE_INDEX_PREFIX = "idx:nerdush:tool-experience:"


# Produce text for this module's workflow.
def _text(value: bytes | str) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else value


# Produce matching keys for this module's workflow.
async def _matching_keys(client: redis.Redis, pattern: str) -> list[bytes | str]:
    return [key async for key in client.scan_iter(match=pattern, count=500)]


# Count without ttl.
async def _count_without_ttl(client: redis.Redis, keys: list[bytes | str]) -> int:
    if not keys:
        return 0
    pipeline = client.pipeline(transaction=False)
    for key in keys:
        pipeline.pttl(key)
    return sum(ttl == -1 for ttl in await pipeline.execute())


# Produce cleanup for this module's workflow.
async def _cleanup(config_path: str, *, apply: bool = False) -> dict[str, Any]:
    settings = load_settings(config_path)
    v1_prefix = f"{settings.topology.redis_prefix.rstrip(':')}:netconf-tools:v1:"
    netconf_pattern = f"{v1_prefix}*"
    clients = {
        db: redis.from_url(settings.redis.url, db=db, decode_responses=False)
        for db in {settings.redis.vector_db, settings.redis.runtime_db}
    }
    vector = clients[settings.redis.vector_db]
    runtime = clients[settings.redis.runtime_db]
    try:
        await asyncio.gather(*(client.ping() for client in clients.values()))
        experience = await _matching_keys(vector, EXPERIENCE_KEYS)
        obsolete_netconf = await _matching_keys(runtime, netconf_pattern)
        indexes = sorted(
            _text(index)
            for index in await vector.execute_command("FT._LIST")
            if _text(index).startswith(EXPERIENCE_INDEX_PREFIX)
        )
        report: dict[str, Any] = {
            "mode": "applied" if apply else "dry-run",
            "vector_db": settings.redis.vector_db,
            "runtime_db": settings.redis.runtime_db,
            "experience_pattern": EXPERIENCE_KEYS,
            "experience_keys": len(experience),
            "experience_keys_without_ttl": await _count_without_ttl(vector, experience),
            "experience_indexes": indexes,
            "netconf_v1_pattern": netconf_pattern,
            "netconf_v1_keys": len(obsolete_netconf),
            "netconf_v1_keys_without_ttl": await _count_without_ttl(runtime, obsolete_netconf),
            "sessions_and_other_indexes_preserved": True,
        }
        if not apply:
            return report

        for name in indexes:
            # Preserve the documents until the explicit, exact-prefix UNLINK
            # below; never let the index's document definition expand deletion.
            await vector.execute_command("FT.DROPINDEX", name)
        removed_experience = 0
        removed_netconf = 0
        for client, keys, field in (
            (vector, experience, "experience"),
            (runtime, obsolete_netconf, "netconf"),
        ):
            for start in range(0, len(keys), 250):
                batch = keys[start : start + 250]
                # SCAN is safe on a live database; check every key again so a
                # concurrent rename cannot widen this deletion.
                prefix = EXPERIENCE_KEYS[:-1] if field == "experience" else v1_prefix
                exact = [key for key in batch if _text(key).startswith(prefix)]
                if exact:
                    deleted = int(await client.unlink(*exact))
                    if field == "experience":
                        removed_experience += deleted
                    else:
                        removed_netconf += deleted
        report["dropped_indexes"] = len(indexes)
        report["removed_experience_keys"] = removed_experience
        report["removed_netconf_v1_keys"] = removed_netconf
        return report
    finally:
        await asyncio.gather(*(client.aclose() for client in clients.values()))


# Run the command-line entry point for this module.
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", default=os.environ.get(
            "NERDUSH_CONFIG", str(Path(__file__).resolve().parents[1] / "config.yml")
        ),
    )
    parser.add_argument("--apply", action="store_true", help="delete only the listed legacy keys and indexes")
    args = parser.parse_args()
    report = asyncio.run(_cleanup(args.config, apply=args.apply))
    print(json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
