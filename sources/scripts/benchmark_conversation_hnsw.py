#!/usr/bin/env python3
"""Read-only HNSW benchmark for conversation segment retrieval.

Fixture format: a JSON array of objects containing query, tenant_id, user_id,
optional session_id, and expected_chunk_ids. No Redis data is written or deleted.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nerdush.bootstrap import build_container
from nerdush.config import load_settings


# Run the requested value.
async def run(config: Path, fixture: Path, k: int) -> int:
    container = build_container(load_settings(config))
    cases = json.loads(fixture.read_text(encoding="utf-8"))
    latencies: list[float] = []
    recalls: list[float] = []
    try:
        await container.conversation_segments.ensure_index()
        for case in cases:
            started = time.perf_counter()
            found = await container.conversation_segments.search(
                str(case["query"]),
                tenant_id=str(case["tenant_id"]),
                user_id=str(case["user_id"]),
                session_id=case.get("session_id"),
                limit=k,
            )
            latencies.append((time.perf_counter() - started) * 1000)
            expected = set(case.get("expected_chunk_ids", []))
            actual = {item.chunk_id for item in found}
            recalls.append(len(expected & actual) / len(expected) if expected else 1.0)
    finally:
        await container.redis.close()
    ordered = sorted(latencies)
    p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))] if ordered else 0
    report = {
        "algorithm": "HNSW",
        "cases": len(cases),
        "k": k,
        "mean_recall_at_k": statistics.fmean(recalls) if recalls else 0,
        "mean_latency_ms": statistics.fmean(latencies) if latencies else 0,
        "p95_latency_ms": p95,
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


# Run the command-line entry point for this module.
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--config", type=Path, default=Path("config.yml"))
    parser.add_argument("-k", type=int, default=5)
    args = parser.parse_args()
    return asyncio.run(run(args.config, args.fixture, args.k))


if __name__ == "__main__":
    raise SystemExit(main())
