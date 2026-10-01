"""Read the raw material of one collection pass, once per source.

Every read goes through this package's own Livestatus reader and its own Redis
fact reader; nothing here imports the first-generation topology package.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .facts import read_facts
from .livestatus import LivestatusError, LivestatusReader

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RawData:
    """Everything one pass collected, keyed by Check_MK host name."""

    hosts: dict[str, dict[str, Any]] = field(default_factory=dict)
    services: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    inventory: dict[str, dict[str, Any]] = field(default_factory=dict)
    facts: dict[str, dict[str, Any]] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)


# Produce the parsed Check_MK HW/SW inventory tree of every monitored host.
def parse_inventory(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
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
            continue
        if isinstance(tree, dict):
            trees[str(row["name"])] = tree
    return trees


async def read_all(reader: LivestatusReader, redis: Any, prefix: str) -> RawData:
    """Fill the raw material of one pass, recording what failed instead of raising."""

    raw = RawData()
    reader.forget()
    try:
        raw.hosts = {str(row["name"]): row for row in await reader.run("all_hosts")}
    except (LivestatusError, OSError, ValueError) as exc:
        raw.failures["livestatus_hosts"] = str(exc)
        logger.exception("TOPOLOGY2 host read failed")
    try:
        for row in await reader.run("all_services"):
            raw.services.setdefault(str(row["host_name"]), []).append(row)
    except (LivestatusError, OSError, ValueError) as exc:
        raw.failures["livestatus_services"] = str(exc)
        logger.exception("TOPOLOGY2 service read failed")
    try:
        raw.inventory = parse_inventory(await reader.run("all_inventory"))
    except (LivestatusError, OSError, ValueError) as exc:
        raw.failures["checkmk_inventory"] = str(exc)
        logger.exception("TOPOLOGY2 inventory read failed")
    try:
        raw.facts = await read_facts(redis, prefix)
    except Exception as exc:  # a missing fact store only makes the pass thinner
        raw.failures["host_facts"] = str(exc)
        logger.exception("TOPOLOGY2 fact read failed")
    return raw
