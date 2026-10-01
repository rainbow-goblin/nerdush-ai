"""Read the raw material of one collection run, once per source.

Facts of one host feed several owner functions, so the run fetches each source
once and hands the result to every function that needs it. Nothing here writes.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

HOST_COLUMNS = ["name", "alias", "address", "groups", "labels"]
SERVICE_COLUMNS = ["host_name", "description", "check_command", "plugin_output"]
INVENTORY_COLUMNS = ["name", "mk_inventory"]


@dataclass(slots=True)
class RawData:
    """Everything one run collected, keyed by host name."""

    hosts: dict[str, dict[str, Any]] = field(default_factory=dict)
    services: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    inventory: dict[str, dict[str, Any]] = field(default_factory=dict)
    facts: dict[str, dict[str, Any]] = field(default_factory=dict)
    nmap: dict[str, dict[str, Any]] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)


# Produce the Check_MK HW/SW inventory tree for every monitored host.
async def read_inventory(client: Any) -> dict[str, dict[str, Any]]:
    """Read the ``mk_inventory`` column and parse the stored tree.

    Check_MK returns the inventory file as a JSON string; a host without a
    successful inventory run returns an empty value and is skipped.
    """

    rows = await client.query("hosts", INVENTORY_COLUMNS)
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


async def read_livestatus(client: Any) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    hosts = {str(row["name"]): row for row in await client.query("hosts", HOST_COLUMNS)}
    services: dict[str, list[dict[str, Any]]] = {}
    for row in await client.query("services", SERVICE_COLUMNS):
        services.setdefault(str(row["host_name"]), []).append(row)
    return hosts, services


# Produce the stored Ansible facts and nmap observations from the existing graph.
def read_resident(repository: Any) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Take facts and nmap observations from the first-generation snapshot.

    This keeps the first run free of new collection: everything the old graph
    already holds is reused as raw material.
    """

    snapshots = repository.capture_resident_snapshots()
    graph = getattr(snapshots.get("graph"), "graph", None) or {}
    cards = snapshots.get("host_cards")
    documents = getattr(cards, "documents", None) or {}
    by_id = {node.get("id"): node for node in graph.get("nodes") or []}
    facts: dict[str, dict[str, Any]] = {}
    nmap: dict[str, dict[str, Any]] = {}
    for node in graph.get("nodes") or []:
        if node.get("type") not in {"host", "logical_object"}:
            continue
        name = str(node.get("name") or "")
        if not name:
            continue
        observations = (node.get("attributes") or {}).get("nmap_observations")
        if isinstance(observations, dict):
            nmap[name] = observations
    for asset, document in documents.items():
        node = by_id.get(asset)
        stored = (document or {}).get("facts")
        if node and isinstance(stored, dict):
            facts[str(node.get("name"))] = stored
    return facts, nmap
