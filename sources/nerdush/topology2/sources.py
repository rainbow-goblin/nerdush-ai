"""Read the raw material of one collection pass, once per source.

Every read goes through this package's own Livestatus reader. There is no
Redis connection and no dependency on first-generation topology snapshots.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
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
    for row in rows:
        raw = row.get("mk_inventory")
        if not raw:
            continue
        try:
            tree = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            logger.warning("TOPOLOGY2 inventory is not JSON host=%s", row.get("name"))
            if failures is not None:
                failures[f"inventory:{row.get('name')}"] = "inventory is not JSON"
            continue
        if isinstance(tree, dict):
            trees[str(row["name"])] = tree
        elif failures is not None:
            failures[f"inventory:{row.get('name')}"] = "inventory is not an object"
    return trees


async def read_all(reader: LivestatusReader) -> RawData:
    """Fill the raw material of one pass, recording what failed instead of raising."""

    raw = RawData()
    reader.forget()
    names = ("all_hosts", "all_services", "all_inventory")
    results = await asyncio.gather(*(reader.run(name) for name in names), return_exceptions=True)
    for name, result in zip(names, results, strict=True):
        if isinstance(result, BaseException):
            if isinstance(result, asyncio.CancelledError):
                raise result
            raw.failures[name] = str(result)
            logger.error("TOPOLOGY2 source read failed query=%s reason=%s", name, result)
        elif name == "all_hosts":
            raw.hosts = {str(row["name"]): row for row in result}
        elif name == "all_services":
            for row in result:
                raw.services.setdefault(str(row["host_name"]), []).append(row)
        else:
            raw.inventory = parse_inventory(result, raw.failures)
    logger.info("TOPOLOGY2 collected hosts=%s inventories=%s services=%s failures=%s",
                len(raw.hosts), len(raw.inventory), sum(map(len, raw.services.values())),
                len(raw.failures))
    return raw
