"""Read the raw material of one collection pass, once per source.

Every read goes through this package's own Livestatus reader. There is no
Redis connection and no dependency on first-generation topology snapshots.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any

from .livestatus import LivestatusReader

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RawData:
    """Everything one pass collected, keyed by Check_MK host name."""

    hosts: dict[str, dict[str, Any]] = field(default_factory=dict)
    services: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    inventory: dict[str, dict[str, Any]] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)


# Produce the parsed Check_MK HW/SW inventory tree of every monitored host.
def parse_inventory(
    rows: list[dict[str, Any]], failures: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Check_MK stores the inventory as a JSON string; empty means never run."""

    trees: dict[str, dict[str, Any]] = {}
    empty = invalid = 0
    for row in rows:
        raw = row.get("mk_inventory")
        if not raw:
            empty += 1
            logger.debug("TOPOLOGY2 inventory absent host=%s", row.get("name"))
            continue
        try:
            tree = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            invalid += 1
            logger.warning("TOPOLOGY2 inventory is not JSON host=%s", row.get("name"))
            if failures is not None:
                failures[f"inventory:{row.get('name')}"] = "inventory is not JSON"
            continue
        if isinstance(tree, dict):
            trees[str(row["name"])] = tree
        else:
            invalid += 1
            logger.warning("TOPOLOGY2 inventory is not an object host=%s", row.get("name"))
            if failures is not None:
                failures[f"inventory:{row.get('name')}"] = "inventory is not an object"
    logger.info("TOPOLOGY2 inventory parsed rows=%s accepted=%s empty=%s invalid=%s",
                len(rows), len(trees), empty, invalid)
    return trees


async def _read_source(reader: LivestatusReader, name: str) -> list[dict[str, Any]]:
    """Measure each concurrent source separately, never logging its row contents."""

    started = perf_counter()
    logger.info("TOPOLOGY2 source started query=%s", name)
    try:
        rows = await reader.run(name)
    except asyncio.CancelledError:
        logger.info("TOPOLOGY2 source cancelled query=%s elapsed_s=%.3f", name, perf_counter() - started)
        raise
    except Exception as exc:
        logger.error("TOPOLOGY2 source read failed query=%s elapsed_s=%.3f error_type=%s",
                     name, perf_counter() - started, type(exc).__name__)
        raise
    logger.info("TOPOLOGY2 source completed query=%s elapsed_s=%.3f rows=%s",
                name, perf_counter() - started, len(rows))
    return rows


async def read_all(reader: LivestatusReader) -> RawData:
    """Fill the raw material of one pass, recording what failed instead of raising."""

    raw = RawData()
    started = perf_counter()
    reader.forget()
    names = ("all_hosts", "all_services", "all_inventory")
    results = await asyncio.gather(*(_read_source(reader, name) for name in names), return_exceptions=True)
    for name, result in zip(names, results, strict=True):
        if isinstance(result, BaseException):
            if isinstance(result, asyncio.CancelledError):
                raise result
            raw.failures[name] = str(result)
        elif name == "all_hosts":
            raw.hosts = {str(row["name"]): row for row in result}
        elif name == "all_services":
            for row in result:
                raw.services.setdefault(str(row["host_name"]), []).append(row)
        else:
            raw.inventory = parse_inventory(result, raw.failures)
    outcome = ("failed" if any(name in raw.failures for name in ("all_hosts", "all_inventory"))
               else "degraded" if raw.failures else "ok")
    logger.log(logging.ERROR if outcome == "failed" else logging.WARNING if outcome == "degraded" else logging.INFO,
               "TOPOLOGY2 collected outcome=%s elapsed_s=%.3f hosts=%s inventories=%s "
               "services=%s failures=%s failed_sources=%s",
               outcome, perf_counter() - started, len(raw.hosts), len(raw.inventory),
               sum(map(len, raw.services.values())), len(raw.failures), ",".join(sorted(raw.failures)) or "none")
    return raw
