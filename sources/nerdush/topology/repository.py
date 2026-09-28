# Versioned Redis topology storage and bounded read queries.
# Writes stage a generation before moving the current pointer; identity, hardware,
# graph, and host-card reads share that version.

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import logging
import socket
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any

from nerdush.config import TopologySettings
from nerdush.tool_runtime import cache_source_enabled, collector_source_enabled

from .card import build_host_card
from .hardware import (
    search_inventory_value,
    select_fact_paths,
    select_hardware_section,
)
from .identity import (
    addresses_from_interface,
    host_selector_spans,
    host_selector_tokens,
    normalize_ipv4,
    normalize_mac,
)
from .projection import compact_diff, compact_graph, compact_node

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _HostIdentitySnapshot:
    generation: str
    references: dict[str, tuple[str, ...]]
    reference_kinds: dict[str, str]
    canonical_names: dict[str, str]
    authoritative_host_count: int


@dataclass(frozen=True, slots=True)
class _GraphSnapshot:
    generation: str
    graph: dict[str, Any]
    nodes_by_id: dict[str, dict[str, Any]]
    identities: dict[str, dict[str, set[str]]]


@dataclass(frozen=True, slots=True)
class _HostCardSnapshot:
    generation: str
    revision: str
    cards: dict[str, dict[str, Any]]
    documents: dict[str, dict[str, Any]]
    services: dict[str, dict[str, Any]]
    hardware_index: list[dict[str, Any]]
    summaries: dict[str, dict[str, Any]]
    node_ids: frozenset[str]


def _node_product_uuid(node: Mapping[str, Any] | None) -> str:
    """Return the hardware uuid recorded for one host node, if any."""
    attributes = (node or {}).get("attributes") or {}
    identity = attributes.get("identity") or {}
    if isinstance(identity, Mapping) and identity.get("uuid"):
        return str(identity["uuid"]).strip()
    facts = attributes.get("facts") or {}
    hardware = facts.get("hardware") if isinstance(facts, Mapping) else None
    if not isinstance(hardware, Mapping):
        return ""
    return str(hardware.get("product_uuid") or "").strip()


# Produce utc now for versioned topology queries.
def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


# Produce service state counts for versioned topology queries.
def _service_state_counts(entries: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in entries:
        key = str(entry.get("state"))
        counts[key] = counts.get(key, 0) + 1
    return counts


class TopologyRepository:
    """Versioned Redis topology with bounded graph queries.

    A complete generation is written first and the ``current`` pointer is moved
    only after validation.  Versioned node/edge documents and relation-specific
    adjacency sets make tool queries independent from the monolithic export.
    """

    # Initialize TopologyRepository from the supplied settings and collaborators.
    def __init__(self, redis_client: Any, settings: TopologySettings) -> None:
        self.redis = redis_client
        self.settings = settings
        self.prefix = settings.redis_prefix.rstrip(":")
        self._graph_snapshot: _GraphSnapshot | None = None
        self._graph_snapshot_lock = asyncio.Lock()
        self._next_graph_snapshot_refresh = 0.0
        self._host_identity_snapshot: _HostIdentitySnapshot | None = None
        self._host_identity_snapshot_lock = asyncio.Lock()
        self._host_card_snapshot: _HostCardSnapshot | None = None
        self._host_card_snapshot_lock = asyncio.Lock()
        self._next_host_card_refresh = 0.0

    # Produce key for versioned topology queries.
    def _key(self, *parts: str) -> str:
        return ":".join((self.prefix, *parts))

    # Create graph snapshot.
    def _make_graph_snapshot(
        self, generation: str, graph: dict[str, Any]
    ) -> _GraphSnapshot:
        return _GraphSnapshot(
            generation=generation,
            graph=graph,
            nodes_by_id={
                str(node["id"]): node
                for node in graph.get("nodes", [])
                if isinstance(node, dict) and node.get("id")
            },
            identities=self._host_identity_index(graph),
        )

    async def delete_generation_artifacts(self, generation: str) -> int:
        """Delete every Redis key owned by one immutable graph generation."""

        selected = str(generation).strip()
        if not selected:
            return 0
        removed = 0
        batch: list[str] = []
        async for key in self.redis.scan_iter(
            match=self._key("generation", selected, "*")
        ):
            batch.append(str(key))
            if len(batch) >= 500:
                removed += int(await self.redis.delete(*batch) or 0)
                batch.clear()
        if batch:
            removed += int(await self.redis.delete(*batch) or 0)
        return removed

    async def cleanup_unretained_generations(self) -> list[str]:
        """Delete generations trimmed from the retained-generation index."""

        retained = {
            str(item)
            for item in await self.redis.lrange(self._key("generations"), 0, -1)
        }
        current = await self.redis.get(self._key("current"))
        if current:
            retained.add(str(current))

        prefix = self._key("generation") + ":"
        suffix = ":graph"
        stale: set[str] = set()
        async for key in self.redis.scan_iter(
            match=self._key("generation", "*", "graph")
        ):
            value = str(key)
            if value.startswith(prefix) and value.endswith(suffix):
                generation = value[len(prefix) : -len(suffix)]
                if generation and generation not in retained:
                    stale.add(generation)
        for generation in sorted(stale):
            await self.delete_generation_artifacts(generation)
        return sorted(stale)

    async def enforce_observation_ttl(self) -> int:
        """Cap legacy and new raw observations at the configured short TTL."""

        maximum = self.settings.observation_ttl_seconds
        updated = 0
        async for key in self.redis.scan_iter(match=self._key("observation", "*")):
            selected = str(key)
            remaining = int(await self.redis.ttl(selected))
            if remaining == -2:
                continue
            if remaining < 0 or remaining > maximum:
                await self.redis.expire(selected, maximum)
                updated += 1
        return updated

    # Publish a validated topology generation as the current read snapshot.
    # The pointer changes only after the generation is complete, keeping concurrent
    # readers on a coherent version.
    async def publish(self, graph: Mapping[str, Any]) -> str:
        generation = str(graph.get("generation") or "").strip()
        if not generation:
            raise ValueError("topology graph has no generation")
        nodes = list(graph.get("nodes", []))
        edges = list(graph.get("edges", []))
        node_ids = {str(item.get("id")) for item in nodes}
        if not node_ids or any(
            str(edge.get("from")) not in node_ids or str(edge.get("to")) not in node_ids
            for edge in edges
        ):
            raise ValueError("topology graph contains missing nodes or dangling edges")
        ttl = self.settings.generation_ttl_seconds
        previous_generation = await self.current_generation()
        pipe = self.redis.pipeline(transaction=True)
        graph_key = self._key("generation", generation, "graph")
        pipe.set(graph_key, json.dumps(dict(graph), ensure_ascii=False), ex=ttl)
        for node in nodes:
            node_id = str(node["id"])
            pipe.set(
                self._key("generation", generation, "node", node_id),
                json.dumps(node, ensure_ascii=False),
                ex=ttl,
            )
            pipe.sadd(self._key("generation", generation, "nodes"), node_id)
        for edge in edges:
            edge_id = str(edge["id"])
            relation = str(edge["relation"])
            source_id, target_id = str(edge["from"]), str(edge["to"])
            pipe.set(
                self._key("generation", generation, "edge", edge_id),
                json.dumps(edge, ensure_ascii=False),
                ex=ttl,
            )
            pipe.sadd(self._key("generation", generation, "edges"), edge_id)
            pipe.sadd(
                self._key("generation", generation, "adj", source_id, relation),
                f"{edge_id}|{target_id}|out",
            )
            pipe.expire(
                self._key("generation", generation, "adj", source_id, relation), ttl
            )
            pipe.sadd(
                self._key("generation", generation, "adj", target_id, relation),
                f"{edge_id}|{source_id}|in",
            )
            pipe.expire(
                self._key("generation", generation, "adj", target_id, relation), ttl
            )
            pipe.sadd(
                self._key("generation", generation, "relations", source_id), relation
            )
            pipe.expire(
                self._key("generation", generation, "relations", source_id), ttl
            )
            pipe.sadd(
                self._key("generation", generation, "relations", target_id), relation
            )
            pipe.expire(
                self._key("generation", generation, "relations", target_id), ttl
            )
        pipe.expire(self._key("generation", generation, "nodes"), ttl)
        pipe.expire(self._key("generation", generation, "edges"), ttl)
        if previous_generation != generation:
            pipe.lpush(self._key("generations"), generation)
        pipe.ltrim(self._key("generations"), 0, self.settings.retained_generations - 1)
        pipe.expire(self._key("generations"), ttl)
        pipe.set(self._key("current"), generation, ex=ttl)
        await pipe.execute()
        # Publish the fully validated local document in one assignment. Other
        # processes observe it on their next cheap generation-pointer refresh.
        self._graph_snapshot = self._make_graph_snapshot(
            generation, copy.deepcopy(dict(graph))
        )
        self._next_graph_snapshot_refresh = (
            time.monotonic() + self.settings.graph_snapshot_refresh_seconds
        )
        self._host_identity_snapshot = None
        self._next_host_card_refresh = 0.0
        await self.cleanup_unretained_generations()
        await self.enforce_observation_ttl()
        return generation

    # Produce current generation for versioned topology queries.
    async def current_generation(self) -> str | None:
        if not (collector_source_enabled("redis") or cache_source_enabled()):
            return None
        value = await self.redis.get(self._key("current"))
        return str(value) if value else None

    def capture_resident_snapshots(self) -> dict[str, Any]:
        """Capture the current in-process snapshot references without Redis reads.

        Snapshots are replaced as a whole, so an export can retain these references
        while background refreshes publish newer objects. Their generation fields
        reveal if a refresh was in progress at capture time.
        """

        return {
            "graph": self._graph_snapshot,
            "identity": self._host_identity_snapshot,
            "host_cards": self._host_card_snapshot,
        }

    async def initialize(self) -> None:
        """Warm topology and retained host facts before serving requests."""

        await self._refresh_graph_snapshot(force=True)
        await self.refresh_host_cards(force=True)

    async def refresh_host_cards(self, *, force: bool = False) -> int:
        """Atomically replace the in-process cards from batched Redis reads.

        Live probes never run during hydration. A pointer change or periodic
        refresh replaces one complete generation; readers keep the old snapshot
        until the new one is ready.
        """
        if not (collector_source_enabled("redis") or cache_source_enabled()):
            return 0
        graph = await self._refresh_graph_snapshot()
        if graph is None:
            self._host_card_snapshot = None
            return 0
        now = time.monotonic()
        cached = self._host_card_snapshot
        if (not force and cached is not None and
                cached.generation == graph.generation and
                now < self._next_host_card_refresh):
            return len(cached.cards)
        async with self._host_card_snapshot_lock:
            graph = await self._refresh_graph_snapshot()
            if graph is None:
                return 0
            now = time.monotonic()
            cached = self._host_card_snapshot
            if (not force and cached is not None and
                    cached.generation == graph.generation and
                    now < self._next_host_card_refresh):
                return len(cached.cards)
            revision = str(await self.redis.get(self._key("host-card", "revision")) or "")
            if (not force and cached is not None and revision and
                    cached.generation == graph.generation and
                    cached.revision == revision):
                self._next_host_card_refresh = now + self.settings.host_card_refresh_seconds
                return len(cached.cards)
            nodes = [item for item in graph.graph.get("nodes", [])
                     if isinstance(item, Mapping) and item.get("type") == "host"
                     and item.get("id") and item.get("name")]
            keys = [self._key("hardware", "current", str(node["id"]))
                    for node in nodes]
            keys.extend(self._key("services", "current", str(node["name"]))
                        for node in nodes)
            keys.append(self._key("hardware", "current", "index"))
            mget = getattr(self.redis, "mget", None)
            raw = (await mget(keys) if callable(mget) else
                   await asyncio.gather(*(self.redis.get(key) for key in keys)))

            # Decode the requested value.
            def decode(value: Any) -> Any:
                if not value:
                    return None
                try:
                    return json.loads(value)
                except (TypeError, ValueError):
                    return None

            count = len(nodes)
            documents: dict[str, dict[str, Any]] = {}
            services: dict[str, dict[str, Any]] = {}
            cards: dict[str, dict[str, Any]] = {}
            for index, node in enumerate(nodes):
                document = decode(raw[index])
                service = decode(raw[index + count])
                host, node_id = str(node["name"]), str(node["id"])
                if isinstance(document, dict):
                    documents[node_id] = document
                if isinstance(service, dict):
                    services[host] = service
                facts = (document or {}).get("facts") if isinstance(document, dict) else None
                cards[host] = build_host_card(
                    node,
                    facts=facts if isinstance(facts, Mapping) else None,
                    services=service if isinstance(service, Mapping) else None,
                    retired_zones=self.settings.retired_dns_zones,
                )
            index = decode(raw[-1])
            self._host_card_snapshot = _HostCardSnapshot(
                graph.generation, revision, cards, documents, services,
                [dict(item) for item in index if isinstance(item, Mapping)]
                if isinstance(index, list) else [],
                {str(node["name"]): compact_node(node) for node in nodes},
                frozenset(str(node["id"]) for node in nodes),
            )
            self._next_host_card_refresh = now + self.settings.host_card_refresh_seconds
            logger.info("HOST_CARD_SNAPSHOT generation=%s hosts=%d hardware=%d services=%d",
                        graph.generation, len(cards), len(documents), len(services))
            return len(cards)

    async def resident_semantic_rows(
        self, hosts: Sequence[str], *, fact_paths: Sequence[str] = ()
    ) -> dict[str, Any]:
        """Select retained values from one resident card generation.

        The caller asks for semantic catalog paths. Missing branches are left
        missing so the planner can use its ordinary Redis/source fallbacks.
        This method performs no collector calls and never invokes a resolver.
        """

        await self.refresh_host_cards()
        snapshot = self._host_card_snapshot
        if snapshot is None:
            return {"results": []}
        patterns = tuple(dict.fromkeys(
            str(path).removeprefix("facts.")
            for path in fact_paths if str(path).startswith("facts.ansible_")
        ))
        selected_roots = {
            pattern.split(".", 1)[0]
            for pattern in patterns
            if "*" not in pattern.split(".", 1)[0]
        }
        rows: list[dict[str, Any]] = []
        for host in dict.fromkeys(str(host).strip() for host in hosts if str(host).strip()):
            card = snapshot.cards.get(host)
            summary = snapshot.summaries.get(host)
            if card is None or summary is None:
                continue
            identity = summary.get("identity") or {}
            capacity = summary.get("capacity") or {}
            hardware = summary.get("hardware") or {}
            collection = summary.get("collection") or {}
            branches = card.get("facts") or {}

            # Produce retained fact for versioned topology queries.
            def retained_fact(name: str) -> Any:
                branch = branches.get(name) if isinstance(branches, Mapping) else None
                return (branch.get("value") if isinstance(branch, Mapping)
                        and branch.get("state") == "value" else None)

            values: dict[str, Any] = {
                "canonical_host": host,
                "primary_ip": identity.get("address"),
                "processor_vcpus": retained_fact("processor_vcpus")
                or capacity.get("processor_vcpus"),
                "memory_mb": retained_fact("memtotal_mb") or capacity.get("memory_mb"),
                "model": retained_fact("product_name")
                or hardware.get("product_name") or identity.get("model"),
                "vendor": retained_fact("system_vendor") or hardware.get("system_vendor"),
                "os": (summary.get("platform") or {}).get("os_name"),
            }
            if patterns and isinstance(branches, Mapping):
                facts = {
                    root: branch["value"]
                    for root in selected_roots
                    if isinstance((branch := branches.get(root.removeprefix("ansible_"))), Mapping)
                    and branch.get("state") == "value"
                }
                if facts:
                    values["facts"] = select_fact_paths(facts, list(patterns))
                enumerations = {
                    root: sorted(str(key) for key in facts[root])
                    for root in selected_roots
                    if root in facts and isinstance(facts[root], Mapping)
                }
            else:
                enumerations = {}
            document = snapshot.documents.get(str(card.get("id") or "")) or {}
            rows.append({
                "host": host,
                "observed_at": document.get("observed_at") or collection.get("observed_at"),
                "values": values,
                "enumerations": enumerations,
            })
        return {
            "generation": snapshot.generation,
            "revision": snapshot.revision,
            "results": rows,
        }

    # Load graph.
    async def _load_graph(self, generation: str) -> dict[str, Any] | None:
        raw = await self.redis.get(self._key("generation", generation, "graph"))
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return value if isinstance(value, dict) else None

    # Refresh graph snapshot.
    async def _refresh_graph_snapshot(
        self, *, force: bool = False
    ) -> _GraphSnapshot | None:
        if not (collector_source_enabled("redis") or cache_source_enabled()):
            return None
        now = time.monotonic()
        cached = self._graph_snapshot
        if not force and cached is not None and now < self._next_graph_snapshot_refresh:
            return cached
        async with self._graph_snapshot_lock:
            now = time.monotonic()
            cached = self._graph_snapshot
            if (
                not force
                and cached is not None
                and now < self._next_graph_snapshot_refresh
            ):
                return cached
            generation = await self.current_generation()
            self._next_graph_snapshot_refresh = (
                now + self.settings.graph_snapshot_refresh_seconds
            )
            if not generation:
                self._graph_snapshot = None
                self._host_identity_snapshot = None
                self._host_card_snapshot = None
                return None
            if cached is not None and cached.generation == generation:
                return cached
            graph = await self._load_graph(generation)
            if graph is None:
                # Keep the last complete snapshot if a pointer is temporarily
                # visible while its generation document cannot be read.
                return cached
            snapshot = self._make_graph_snapshot(generation, graph)
            self._graph_snapshot = snapshot
            self._host_identity_snapshot = None
            self._next_host_card_refresh = 0.0
            return snapshot

    # Retrieve graph.
    async def get_graph(self, generation: str = "current") -> dict[str, Any] | None:
        if generation in {"", "current", "latest"}:
            snapshot = await self._refresh_graph_snapshot()
            return copy.deepcopy(snapshot.graph) if snapshot else None
        # A caller may have just read the current generation pointer to require
        # immediate discovery visibility.  That check does not require loading
        # the same generation document from Redis a second time.
        snapshot = self._graph_snapshot
        if snapshot is not None and snapshot.generation == str(generation):
            return copy.deepcopy(snapshot.graph)
        if not collector_source_enabled("redis"):
            return None
        graph = await self._load_graph(str(generation))
        return copy.deepcopy(graph) if graph else None

    async def save_host_services(
        self,
        generation: str,
        services: Mapping[str, list[Mapping[str, Any]]],
    ) -> None:
        """Persist Check_MK service states per host, by generation and as current.

        Service states are the most actionable evidence the estate produces and
        they were kept nowhere: the graph carries scanned network endpoints, not
        monitored services, so a warning was lost as soon as the run finished.
        """
        selected = str(generation).strip()
        if not selected:
            raise ValueError("service snapshot has no generation")
        index: list[dict[str, Any]] = []
        for host, entries in services.items():
            document = {
                "host": host,
                "generation": selected,
                "observed_at": _utc_now(),
                "count": len(entries),
                "by_state": _service_state_counts(entries),
                "services": [dict(entry) for entry in entries],
            }
            payload = json.dumps(document, ensure_ascii=False, default=str)
            await self.redis.set(
                self._key("generation", selected, "services", host),
                payload,
                ex=self.settings.generation_ttl_seconds,
            )
            await self.redis.set(
                self._key("services", "current", host),
                payload,
                ex=self.settings.durable_ttl_seconds,
            )
            index.append(
                {
                    "host": host,
                    "count": document["count"],
                    "by_state": document["by_state"],
                }
            )
        await self.redis.set(
            self._key("services", "current", "index"),
            json.dumps(sorted(index, key=lambda item: str(item["host"]))),
            ex=self.settings.durable_ttl_seconds,
        )
        await self.redis.set(self._key("host-card", "revision"), uuid.uuid4().hex,
                             ex=self.settings.durable_ttl_seconds)
        self._next_host_card_refresh = 0.0

    async def get_host_services(self, host: str) -> dict[str, Any] | None:
        """Return the last known Check_MK service states for one host."""
        if hasattr(self, "_host_card_snapshot_lock"):
            await self.refresh_host_cards()
        snapshot = getattr(self, "_host_card_snapshot", None)
        if snapshot is not None and str(host) in snapshot.cards:
            value = snapshot.services.get(str(host))
            return copy.deepcopy(value) if value is not None else None
        raw = await self.redis.get(self._key("services", "current", str(host)))
        if not raw:
            return None
        try:
            document = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return document if isinstance(document, dict) else None

    async def save_hardware_inventory(
        self,
        generation: str,
        documents: Mapping[str, Mapping[str, Any]],
    ) -> None:
        """Persist complete sanitized per-host hardware documents by generation."""

        selected = str(generation).strip()
        if not selected:
            raise ValueError("hardware inventory has no generation")
        ttl = self.settings.generation_ttl_seconds
        current_index_raw = await self.redis.get(
            self._key("hardware", "current", "index")
        )
        current_index = json.loads(current_index_raw) if current_index_raw else []
        current_by_id = {
            str(item.get("id")): item
            for item in current_index
            if isinstance(item, Mapping) and item.get("id")
        }
        for node_id in list(current_by_id):
            if not await self.redis.get(self._key("hardware", "current", node_id)):
                current_by_id.pop(node_id, None)
        generation_index: list[dict[str, Any]] = []
        for node_id, document in documents.items():
            value = dict(document)
            host = value.get("host", {})
            summary = value.get("summary", {})
            item = {
                "id": str(node_id),
                "name": host.get("name") if isinstance(host, Mapping) else None,
                "address": host.get("address") if isinstance(host, Mapping) else None,
                "source": value.get("source"),
                "observed_at": value.get("observed_at"),
                "generation": selected,
                "fact_count": (
                    summary.get("fact_count") if isinstance(summary, Mapping) else None
                ),
            }
            generation_index.append(item)
            current_by_id[str(node_id)] = item
            await self.redis.set(
                self._key("generation", selected, "hardware", str(node_id)),
                json.dumps(value, ensure_ascii=False, default=str),
                ex=ttl,
            )
            await self.redis.set(
                self._key("hardware", "current", str(node_id)),
                json.dumps(value, ensure_ascii=False, default=str),
                ex=self.settings.durable_ttl_seconds,
            )
        await self.redis.set(
            self._key("generation", selected, "hardware", "index"),
            json.dumps(
                sorted(generation_index, key=lambda item: str(item.get("name")))
            ),
            ex=ttl,
        )
        if documents:
            await self.redis.set(
                self._key("hardware", "current", "index"),
                json.dumps(
                    sorted(
                        current_by_id.values(),
                        key=lambda item: str(item.get("name")),
                    )
                ),
                ex=ttl,
            )
            await self.redis.set(self._key("host-card", "revision"), uuid.uuid4().hex,
                                 ex=self.settings.durable_ttl_seconds)
        self._next_host_card_refresh = 0.0

    # List hardware inventory.
    async def list_hardware_inventory(
        self, limit: int = 500, generation: str = "current"
    ) -> dict[str, Any]:
        selected = generation
        if generation in {"", "current", "latest"}:
            snapshot = await self._refresh_graph_snapshot()
            selected = snapshot.generation if snapshot else ""
        if not selected:
            return {"generation": None, "hosts": [], "count": 0}
        if generation in {"", "current", "latest"}:
            hosts = await self._hardware_index()
        else:
            raw = await self.redis.get(self._key("generation", selected, "hardware", "index"))
            hosts = json.loads(raw) if raw else []
        bounded = max(1, min(int(limit), 500))
        run = await self.get_run("latest") or {}
        steps = run.get("steps", {}) if isinstance(run, Mapping) else {}
        return {
            "generation": selected,
            "count": len(hosts),
            "hosts": hosts[:bounded],
            "truncated": len(hosts) > bounded,
            "collection": {
                "run_id": run.get("run_id") if isinstance(run, Mapping) else None,
                "ansible_facts": (
                    steps.get("ansible_facts", {}) if isinstance(steps, Mapping) else {}
                ),
                "hardware_inventory": (
                    steps.get("hardware_inventory", {})
                    if isinstance(steps, Mapping)
                    else {}
                ),
            },
        }

    # Retrieve hardware inventory.
    async def get_hardware_inventory(
        self,
        query: str,
        *,
        section: str = "summary",
        fact: str = "",
        generation: str = "current",
    ) -> dict[str, Any]:
        selected = generation
        if generation in {"", "current", "latest"}:
            snapshot = await self._refresh_graph_snapshot()
            selected = snapshot.generation if snapshot else ""
        node = await self.resolve_asset(
            query, "current" if generation in {"", "current", "latest"} else selected
        )
        if not selected or not node or node.get("type") != "host":
            return {
                "error": "hardware_host_not_found_or_ambiguous",
                "query": query,
            }
        document = (
            await self._hardware_document(str(node["id"]))
            if generation in {"", "current", "latest"}
            else None
        )
        resident = self._host_card_snapshot if generation in {"", "current", "latest"} else None
        known_missing = (
            resident is not None and resident.generation == selected
            and str(node["id"]) in resident.node_ids
            and str(node["id"]) not in resident.documents
        )
        if document is None and not known_missing:
            raw = await self.redis.get(
                self._key("generation", selected, "hardware", str(node["id"]))
            )
            if not raw:
                raw = await self.redis.get(
                    self._key("hardware", "current", str(node["id"]))
                )
            document = json.loads(raw) if raw else None
        if document is None:
            return {
                "error": "hardware_inventory_unavailable",
                "host": node.get("name"),
                "generation": selected,
            }
        selected_fact = str(fact).strip()
        if selected_fact:
            facts = document.get("facts", {})
            if selected_fact not in facts:
                return {
                    "error": "hardware_fact_not_found",
                    "host": node.get("name"),
                    "fact": selected_fact,
                }
            return {
                "schema": document.get("schema"),
                "generation": document.get("generation"),
                "observed_at": document.get("observed_at"),
                "source": document.get("source"),
                "host": document.get("host"),
                "fact": selected_fact,
                "value": facts[selected_fact],
            }
        return select_hardware_section(document, section)

    # Produce hardware index for versioned topology queries.
    async def _hardware_index(self) -> list[dict[str, Any]]:
        if hasattr(self, "_host_card_snapshot_lock"):
            await self.refresh_host_cards()
        if self._host_card_snapshot is not None:
            return copy.deepcopy(self._host_card_snapshot.hardware_index)
        raw = await self.redis.get(self._key("hardware", "current", "index"))
        value = json.loads(raw) if raw else []
        return [dict(item) for item in value if isinstance(item, Mapping)]

    # Produce hardware document for versioned topology queries.
    async def _hardware_document(self, node_id: str) -> dict[str, Any] | None:
        if hasattr(self, "_host_card_snapshot_lock"):
            await self.refresh_host_cards()
        if self._host_card_snapshot is not None:
            value = self._host_card_snapshot.documents.get(str(node_id))
            if value is not None:
                return copy.deepcopy(value)
            if str(node_id) in self._host_card_snapshot.node_ids:
                return None
        if not collector_source_enabled("redis"):
            return None
        raw = await self.redis.get(self._key("hardware", "current", str(node_id)))
        return json.loads(raw) if raw else None

    async def _hardware_documents(
        self, node_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """Read a bounded hardware page in one Redis round trip."""
        selected = tuple(dict.fromkeys(str(node_id) for node_id in node_ids))
        if not selected:
            return {}
        if hasattr(self, "_host_card_snapshot_lock"):
            await self.refresh_host_cards()
        snapshot = getattr(self, "_host_card_snapshot", None)
        if snapshot is not None:
            found = {node_id: copy.deepcopy(snapshot.documents[node_id])
                     for node_id in selected if node_id in snapshot.documents}
            if all(node_id in snapshot.node_ids for node_id in selected):
                return found
            selected = tuple(node_id for node_id in selected
                             if node_id not in snapshot.node_ids)
        else:
            found = {}
        if not collector_source_enabled("redis"):
            return found
        keys = [self._key("hardware", "current", node_id) for node_id in selected]
        mget = getattr(self.redis, "mget", None)
        raw_documents = (
            await mget(keys)
            if callable(mget)
            else await asyncio.gather(*(self.redis.get(key) for key in keys))
        )
        documents: dict[str, dict[str, Any]] = found
        for node_id, raw in zip(selected, raw_documents, strict=True):
            if not raw:
                continue
            try:
                document = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(document, dict):
                documents[node_id] = document
        return documents

    def _unique_authoritative_hosts(
        self, graph: Mapping[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """Index verified canonical names once, rejecting alias collisions.

        Model/planner bulk calls usually carry canonical names from target-set
        resolution.  Public callers can pass arbitrary selectors, so an exact
        name is fast only when it identifies exactly one authoritative host and
        no other authoritative host advertises it as an alias.  Everything else
        still goes through the general resolver.
        """

        candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
        references: dict[str, set[str]] = defaultdict(set)
        identities = self._host_identity_index(graph)
        for item in graph.get("nodes", []):
            if not isinstance(item, Mapping) or item.get("type") != "host":
                continue
            if not self._is_authoritative_host(item):
                continue
            node = dict(item)
            node_id = str(item.get("id") or "")
            key = str(item.get("name") or "").casefold()
            if not key or not node_id:
                continue
            candidates[key].append(node)
            for alias in identities.get(node_id, {}).get("names", set()):
                references[str(alias).casefold()].add(node_id)
        return {
            key: nodes[0]
            for key, nodes in candidates.items()
            if len(nodes) == 1
            and references.get(key) == {str(nodes[0]["id"])}
        }

    # Select hardware entries.
    async def _select_hardware_entries(self, hosts: str) -> dict[str, Any]:
        index = await self._hardware_index()
        if not str(hosts).strip():
            return {"entries": index, "errors": []}
        by_id = {str(item.get("id")): item for item in index}
        graph = await self.get_graph()
        by_name = self._unique_authoritative_hosts(graph or {})
        entries: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for selector in dict.fromkeys(
            item.strip() for item in str(hosts).split(",") if item.strip()
        ):
            node = by_name.get(selector.casefold())
            if node is None:
                node = await self.resolve_asset(selector)
            node_id = str(node.get("id")) if node else ""
            if not node_id or node_id not in by_id:
                errors.append(
                    {
                        "host": selector,
                        "error": "hardware_inventory_unavailable_or_ambiguous",
                    }
                )
                continue
            entries.append(by_id[node_id])
        return {"entries": entries, "errors": errors}

    async def query_hardware_inventory(
        self,
        *,
        paths: str,
        hosts: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Select the same arbitrary fact paths across selected or all hosts."""

        patterns = [item.strip() for item in str(paths).split(",") if item.strip()]
        if not patterns:
            return {
                "error": "hardware_fact_paths_required",
                "examples": [
                    "ansible_product_*",
                    "ansible_devices.*.model",
                    "ansible_devices.*.serial",
                    "ansible_processor_*",
                ],
            }
        selected = await self._select_hardware_entries(hosts)
        entries = selected["entries"]
        bounded_offset = max(0, int(offset))
        bounded_limit = max(1, min(int(limit), 500))
        page = entries[bounded_offset : bounded_offset + bounded_limit]
        documents = await self._hardware_documents(
            [str(entry.get("id")) for entry in page]
        )
        rows: list[dict[str, Any]] = []
        for entry in page:
            document = documents.get(str(entry.get("id")))
            if not document:
                continue
            facts = document.get("facts", {})
            roots = {
                pattern.split(".", 1)[0]
                for pattern in patterns if ".*" in pattern
            }
            rows.append(
                {
                    "host": document.get("host"),
                    "source": document.get("source"),
                    "observed_at": document.get("observed_at"),
                    "values": select_fact_paths(
                        facts if isinstance(facts, Mapping) else {}, patterns
                    ),
                    "enumerations": {
                        root: sorted(str(key) for key in facts[root])
                        for root in roots
                        if isinstance(facts, Mapping)
                        and isinstance(facts.get(root), Mapping)
                    },
                }
            )
        next_offset = bounded_offset + len(page)
        return {
            "paths": patterns,
            "available_hosts": len(entries),
            "offset": bounded_offset,
            "count": len(rows),
            "next_offset": next_offset if next_offset < len(entries) else None,
            "results": rows,
            "selection_errors": selected["errors"],
        }

    async def search_infrastructure_inventory(
        self,
        query: str,
        *,
        host: str = "",
        include_hardware: bool = True,
        include_topology: bool = True,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Search arbitrary keys and scalar values in hardware and topology."""

        needle = str(query).strip()
        if not needle:
            return {"error": "infrastructure_search_query_required"}
        bounded_limit = max(1, min(int(limit), 500))
        results: list[dict[str, Any]] = []
        truncated = False
        selected = (
            await self._select_hardware_entries(host)
            if include_hardware
            else {"entries": [], "errors": []}
        )
        topology_ids: set[str] = set()
        topology_selection_errors: list[dict[str, str]] = []
        if include_topology and host:
            topology_host = await self.resolve_asset(host)
            if topology_host and topology_host.get("type") == "host":
                topology_ids.add(str(topology_host.get("id")))
            else:
                topology_selection_errors.append(
                    {"host": host, "error": "host_not_found_or_ambiguous"}
                )
        if include_hardware:
            documents = await self._hardware_documents(
                [str(entry.get("id")) for entry in selected["entries"]]
            )
            for entry in selected["entries"]:
                remaining = bounded_limit - len(results)
                if remaining <= 0:
                    truncated = True
                    break
                document = documents.get(str(entry.get("id")))
                if not document:
                    continue
                matches, cut = search_inventory_value(
                    document.get("facts", {}), needle, limit=remaining
                )
                for match in matches:
                    results.append(
                        {
                            "source": "hardware_inventory",
                            "host": document.get("host"),
                            "observed_at": document.get("observed_at"),
                            **match,
                        }
                    )
                truncated = truncated or cut
        if include_topology and len(results) < bounded_limit:
            graph = await self.get_graph()
            if graph:
                nodes = list(graph.get("nodes", []))
                host_names = {
                    str(node.get("id")): str(node.get("name"))
                    for node in nodes
                    if node.get("type") == "host" and node.get("name")
                }
                providers: dict[str, set[str]] = defaultdict(set)
                for edge in graph.get("edges", []):
                    if edge.get("relation") in {"runs_on", "hosted_on", "part_of"}:
                        name = host_names.get(str(edge.get("to")))
                        if name:
                            providers[str(edge.get("from"))].add(name)
                if host:
                    owners = {
                        str(edge.get("from")): str(edge.get("to"))
                        for edge in graph.get("edges", [])
                        if edge.get("relation") == "part_of"
                    }
                    nodes = [
                        node
                        for node in nodes
                        if str(node.get("id")) in topology_ids
                        or owners.get(str(node.get("id"))) in topology_ids
                    ]
                for node in nodes:
                    remaining = bounded_limit - len(results)
                    if remaining <= 0:
                        truncated = True
                        break
                    matches, cut = search_inventory_value(node, needle, limit=remaining)
                    for match in matches:
                        results.append(
                            {
                                "source": "canonical_topology",
                                "asset": {
                                    "id": node.get("id"),
                                    "type": node.get("type"),
                                    "name": node.get("name"),
                                },
                                "provider_hosts": sorted(
                                    providers.get(str(node.get("id")), ())
                                ),
                                **match,
                            }
                        )
                    truncated = truncated or cut
        return {
            "query": needle,
            "host": host or None,
            "count": len(results),
            "limit": bounded_limit,
            "truncated": truncated,
            "results": results,
            "selection_errors": selected["errors"] + topology_selection_errors,
        }

    async def get_network_inventory(
        self,
        *,
        hosts: str = "",
        host_patterns: str = "",
        include_dependencies: bool = False,
        offset: int = 0,
        limit: int = 500,
        view: str = "summary",
        fields: str = "",
        selector: str = "",
    ) -> dict[str, Any]:
        """Return a bounded inventory view with explicit coverage metadata.

        The default summary is a semantic projection: it covers every selected
        canonical host while exposing only list-level fields. Details is the
        explicit opt-in for raw network facts and remains cursor-paginated.
        """
        graph = await self.get_graph()
        if not graph:
            return {"error": "topology_unavailable"}
        selected_view = str(view or "summary").strip().lower()
        if selected_view not in {"summary", "details"}:
            return {
                "error": "unsupported_inventory_view",
                "view": selected_view,
                "supported_views": ["summary", "details"],
            }
        requested_fields = list(
            dict.fromkeys(
                value.strip() for value in str(fields).split(",") if value.strip()
            )
        )
        supported_fields = {
            "addresses", "vendor", "model", "memory_mb", "processor_vcpus",
            "storage_devices", "observed_at", "sources",
        }
        # The canonical name and primary IP are always in the summary.
        requested_fields = [name for name in requested_fields if name not in {
            "canonical_host", "name", "primary_ip", "address",
        }]
        unknown_fields = sorted(set(requested_fields) - supported_fields)
        if unknown_fields or (requested_fields and selected_view != "summary"):
            return {
                "error": "unsupported_inventory_fields",
                "unsupported": unknown_fields,
                "supported_fields": sorted(supported_fields),
                "view": selected_view,
            }

        all_nodes = list(graph.get("nodes", []))
        host_nodes = sorted(
            (node for node in all_nodes if node.get("type") == "host"),
            key=lambda node: str(node.get("name") or node.get("id") or "").casefold(),
        )
        selection_errors: list[dict[str, str]] = []
        if str(hosts).strip():
            by_name = self._unique_authoritative_hosts(graph)
            selected_nodes: list[dict[str, Any]] = []
            seen_host_ids: set[str] = set()
            for host_selector in dict.fromkeys(
                item.strip() for item in str(hosts).split(",") if item.strip()
            ):
                node = by_name.get(host_selector.casefold())
                if node is None:
                    node = await self.resolve_asset(host_selector)
                if not node or node.get("type") != "host":
                    selection_errors.append(
                        {"host": host_selector, "error": "host_not_found_or_ambiguous"}
                    )
                else:
                    node_id = str(node.get("id"))
                    if node_id not in seen_host_ids:
                        seen_host_ids.add(node_id)
                        selected_nodes.append(node)
            host_nodes = selected_nodes
        patterns = [
            item.strip().casefold()
            for item in str(host_patterns).split(",")
            if item.strip()
        ]
        if patterns:
            host_nodes = [
                node
                for node in host_nodes
                if any(
                    fnmatchcase(str(node.get("name") or "").casefold(), pattern)
                    for pattern in patterns
                )
            ]

        selector_clauses = [
            clause.strip() for clause in str(selector).split(";") if clause.strip()
        ]
        for clause in selector_clauses:
            kind, separator, value = clause.partition(":")
            kind, value = kind.casefold().strip(), value.strip()
            if not separator or not value or kind not in {
                "network", "group", "platform", "virtualization", "asset_kind", "exclude"
            }:
                return {
                    "error": "unsupported_asset_selector",
                    "selector": clause,
                    "supported": [
                        "network:NET52", "group:group-name", "platform:linux",
                        "virtualization:host", "virtualization:guest",
                        "asset_kind:compute", "exclude:host1,host2",
                    ],
                }
            if kind == "network":
                networks = [
                    node for node in all_nodes
                    if node.get("type") == "network"
                    and (
                        str(node.get("name") or "").casefold() == value.casefold()
                        or str((node.get("attributes") or {}).get("network_id") or "").casefold()
                        == value.casefold()
                    )
                ]
                if not networks:
                    return {"error": "network_not_found", "selector": clause}
                network_ids = {str(node.get("id")) for node in networks}
                members = {
                    str(edge.get("from")) for edge in graph.get("edges", [])
                    if edge.get("relation") == "member_of_network"
                    and str(edge.get("to")) in network_ids
                }
                host_nodes = [node for node in host_nodes if str(node.get("id")) in members]
            elif kind == "group":
                known_groups = {
                    str(group)
                    for node in all_nodes if node.get("type") == "host"
                    for group in (node.get("attributes") or {}).get("checkmk_groups", [])
                }
                if value.casefold() not in {name.casefold() for name in known_groups}:
                    return {
                        "error": "group_not_found",
                        "selector": clause,
                        "available_groups": sorted(known_groups),
                    }
                host_nodes = [
                    node for node in host_nodes
                    if value.casefold() in {
                        str(group).casefold()
                        for group in (node.get("attributes") or {}).get("checkmk_groups", [])
                    }
                ]
            elif kind == "platform":
                known_platforms = {
                    str(compact_node(node).get("platform", {}).get("family") or "")
                    for node in all_nodes if node.get("type") == "host"
                }
                if value.casefold() not in {name.casefold() for name in known_platforms}:
                    return {
                        "error": "platform_not_found",
                        "selector": clause,
                        "available_platforms": sorted(known_platforms),
                    }
                host_nodes = [
                    node for node in host_nodes
                    if str(compact_node(node).get("platform", {}).get("family") or "").casefold()
                    == value.casefold()
                ]
            elif kind == "virtualization":
                if value.casefold() not in {"host", "guest"}:
                    return {
                        "error": "unsupported_virtualization_role",
                        "selector": clause,
                        "supported": ["virtualization:host", "virtualization:guest"],
                    }
                # Produce virtualization role for versioned topology queries.
                def virtualization_role(node: Mapping[str, Any]) -> str:
                    attributes = node.get("attributes")
                    facts = attributes.get("facts") if isinstance(attributes, Mapping) else None
                    return str(
                        facts.get("virtualization_role") if isinstance(facts, Mapping) else ""
                    ).casefold()

                host_nodes = [
                    node for node in host_nodes
                    if virtualization_role(node) == value.casefold()
                ]
            elif kind == "asset_kind":
                if value.casefold() != "compute":
                    return {
                        "error": "unsupported_asset_kind",
                        "selector": clause,
                        "supported": ["asset_kind:compute"],
                    }
                # OS/platform evidence identifies compute hosts independently
                # of their virtual placement. Unknown types and network devices
                # must not be guessed into a physical-server inventory.
                host_nodes = [
                    node for node in host_nodes
                    if str(compact_node(node).get("platform", {}).get("kind") or "")
                    in {"unix_host", "windows_host"}
                ]
            else:
                excluded = {name.strip().casefold() for name in value.split(",")}
                known_names = {
                    str(node.get("name") or "").casefold() for node in all_nodes
                    if node.get("type") == "host"
                }
                selection_errors.extend(
                    {"host": name, "error": "excluded_host_not_found"}
                    for name in sorted(excluded - known_names)
                )
                host_nodes = [
                    node for node in host_nodes
                    if str(node.get("name") or "").casefold() not in excluded
                ]

        bounded_offset = max(0, int(offset))
        bounded_limit = max(1, min(
            int(limit),
            self.settings.inventory_details_page_hosts
            if selected_view == "details" else 500,
        ))
        page = host_nodes[bounded_offset : bounded_offset + bounded_limit]
        node_ids = {str(item.get("id")) for item in page}
        nodes = {str(node.get("id")): node for node in all_nodes}
        owners = {
            str(edge.get("from")): str(edge.get("to"))
            for edge in graph.get("edges", [])
            if edge.get("relation") == "part_of"
        }
        interfaces_by_owner: dict[str, list[dict[str, Any]]] = {}
        for interface_id, owner_id in owners.items():
            interface = nodes.get(interface_id)
            if interface and interface.get("type") == "interface":
                interfaces_by_owner.setdefault(owner_id, []).append(interface)

        results: list[dict[str, Any]] = []
        for node in page:
            node_id = str(node.get("id"))
            attributes = node.get("attributes", {})
            if selected_view == "summary":
                summary = compact_node(node)
                identity = summary.get("identity", {})
                platform = summary.get("platform", {})
                capacity = summary.get("capacity", {})
                management = summary.get("management", {})
                collection = summary.get("collection", {})
                hardware = summary.get("hardware", {})
                raw_identity = (
                    attributes.get("identity", {})
                    if isinstance(attributes, Mapping) else {}
                )
                available = {
                    "addresses": identity.get("verified_ips") or (
                        raw_identity.get("verified_ips") if isinstance(raw_identity, Mapping)
                        else None
                    ) or (
                        attributes.get("addresses") if isinstance(attributes, Mapping)
                        else None
                    ),
                    "vendor": hardware.get("system_vendor"),
                    "model": hardware.get("product_name") or identity.get("model"),
                    "memory_mb": capacity.get("memory_mb"),
                    "processor_vcpus": capacity.get("processor_vcpus"),
                    "storage_devices": (
                        summary.get("inventory_counts", {}).get("storage_devices")
                        if collection.get("facts_available") else None
                    ),
                    "observed_at": collection.get("observed_at"),
                    "sources": collection.get("sources"),
                }
                row = {
                        "canonical_host": node.get("name"),
                        "primary_ip": identity.get("address"),
                        "os": platform.get("os_name") or platform.get("family"),
                        "asset_kind": platform.get("kind"),
                        "virtualization": capacity.get("virtualization_role"),
                        "monitoring": (
                            "checkmk"
                            if management.get("monitored")
                            else "not_monitored"
                        ),
                        "hardware_inventory_available": collection.get(
                            "facts_available"
                        ),
                    }
                row.update({name: available[name] for name in requested_fields})
                if requested_fields:
                    row["field_status"] = {
                        name: "present" if available[name] is not None else "unavailable"
                        for name in requested_fields
                    }
                results.append(row)
                continue

            document = await self._hardware_document(node_id)
            network = (
                select_hardware_section(document, "network")
                if document
                else {"facts": {}}
            )
            results.append(
                {
                    "host": {
                        "id": node_id,
                        "name": node.get("name"),
                        "aliases": node.get("aliases", []),
                        "address": (
                            attributes.get("address")
                            if isinstance(attributes, Mapping)
                            else None
                        ),
                    },
                    "hardware_inventory_available": bool(document),
                    "source": document.get("source") if document else None,
                    "observed_at": document.get("observed_at") if document else None,
                    "facts": network.get("facts", {}),
                    "topology_interfaces": interfaces_by_owner.get(node_id, []),
                    "topology_sources": node.get("sources", []),
                    "platform_network": (
                        attributes.get("pfsense", {})
                        if isinstance(attributes, Mapping)
                        else {}
                    ),
                }
            )

        relationships: list[dict[str, Any]] = []
        if include_dependencies:
            for edge in graph.get("edges", []):
                if edge.get("relation") == "part_of":
                    continue
                source = str(edge.get("from"))
                target = str(edge.get("to"))
                source_owner = owners.get(source, source)
                target_owner = owners.get(target, target)
                if source_owner not in node_ids and target_owner not in node_ids:
                    continue
                if selected_view == "summary":
                    relationships.append(
                        {
                            "relation": edge.get("relation"),
                            "from": nodes.get(source_owner, {}).get("name"),
                            "to": nodes.get(target_owner, {}).get("name"),
                            "causal": bool(edge.get("causal")),
                        }
                    )
                    continue
                relationships.append(
                    {
                        "relation": edge.get("relation"),
                        "from": {
                            "id": source,
                            "name": nodes.get(source, {}).get("name"),
                            "owner": source_owner,
                        },
                        "to": {
                            "id": target,
                            "name": nodes.get(target, {}).get("name"),
                            "owner": target_owner,
                        },
                        "directed": bool(edge.get("directed")),
                        "causal": bool(edge.get("causal")),
                        "attributes": edge.get("attributes", {}),
                        "sources": edge.get("sources", []),
                    }
                )

        next_offset = bounded_offset + len(page)
        complete = next_offset >= len(host_nodes)
        result: dict[str, Any] = {
            "view": selected_view,
            "available_hosts": len(host_nodes),
            "offset": bounded_offset,
            "count": len(results),
            "next_offset": None if complete else next_offset,
            "hosts": results,
            "relationships": relationships,
            "selection_errors": selection_errors,
            "selector": selector or None,
            "coverage": {
                "complete": complete,
                "returned_hosts": len(results),
                "available_hosts": len(host_nodes),
                "requested_fields_complete": not selection_errors and all(
                    all(status == "present" for status in row.get("field_status", {}).values())
                    for row in results
                ),
            },
        }
        if selected_view == "summary":
            result["projection"] = {
                "format": "network-inventory-summary/v1",
                "compression": "semantic",
                "fields": [
                    "canonical_host",
                    "primary_ip",
                    "os",
                    "asset_kind",
                    "virtualization",
                    "monitoring",
                    "hardware_inventory_available",
                    *requested_fields,
                ],
            }
        return result

    async def resolve_target_set(
        self,
        *,
        hosts: str = "",
        name_patterns: str = "",
        selector: str = "",
    ) -> dict[str, Any]:
        """Resolve one host-set selector to canonical topology identities.

        Selection is evaluated against the same current Redis topology used by
        inventory projection. The result contains identities, not evidence, and
        is intended to be shared by every downstream collector.
        """

        graph = await self.get_graph()
        if not graph:
            return {
                "status": "unavailable",
                "error": "topology_unavailable",
                "targets": [],
            }

        rows: list[dict[str, Any]] = []
        selection_errors: list[dict[str, str]] = []
        offset = 0
        page_size = max(1, int(self.settings.inventory_details_page_hosts))
        while True:
            page = await self.get_network_inventory(
                hosts=hosts,
                host_patterns=name_patterns,
                selector=selector,
                offset=offset,
                limit=page_size,
                view="summary",
            )
            if page.get("error"):
                return {
                    "status": "invalid",
                    "error": str(page.get("error")),
                    "selector": page.get("selector") or selector,
                    "details": page,
                    "targets": [],
                }
            rows.extend(
                item for item in page.get("hosts", []) if isinstance(item, Mapping)
            )
            selection_errors.extend(
                item
                for item in page.get("selection_errors", [])
                if isinstance(item, Mapping)
            )
            next_offset = page.get("next_offset")
            if next_offset is None:
                break
            offset = int(next_offset)

        nodes_by_name = {
            str(node.get("name") or "").casefold(): node
            for node in graph.get("nodes", [])
            if isinstance(node, Mapping) and node.get("type") == "host"
        }
        identities = self._host_identity_index(graph)
        targets: list[dict[str, Any]] = []
        for row in rows:
            canonical_name = str(row.get("canonical_host") or "").strip()
            node = nodes_by_name.get(canonical_name.casefold())
            if node is None or not self._is_authoritative_host(node):
                selection_errors.append(
                    {
                        "host": canonical_name,
                        "error": "host_identity_not_authoritative",
                    }
                )
                continue
            node_id = str(node.get("id") or "")
            attributes = node.get("attributes")
            attributes = attributes if isinstance(attributes, Mapping) else {}
            identity = identities.get(node_id, {})
            names = {
                str(value).strip()
                for value in identity.get("names", set())
                if str(value).strip()
            }
            targets.append(
                {
                    "asset_id": node_id,
                    "canonical_name": canonical_name,
                    "aliases": sorted(
                        value for value in names if value.casefold() != canonical_name.casefold()
                    ),
                    "locators": {
                        "checkmk_host": (
                            canonical_name
                            if "checkmk_livestatus" in node.get("sources", [])
                            else ""
                        ),
                        "inventory_host": str(
                            attributes.get("ansible_inventory_name") or ""
                        ).strip(),
                        "address": str(
                            row.get("primary_ip") or attributes.get("address") or ""
                        ).strip(),
                    },
                }
            )

        targets.sort(key=lambda item: str(item["canonical_name"]).casefold())
        selection = {
            "hosts": [item for item in str(hosts).split(",") if item.strip()],
            "name_patterns": [
                item for item in str(name_patterns).split(",") if item.strip()
            ],
            "selector": selector,
            "source": (
                "topology_redis" if collector_source_enabled("redis")
                else "resident_topology"
            ),
        }
        if not targets:
            return {
                "status": "not_found",
                "error": "target_set_empty",
                "scope": "set",
                "targets": [],
                "selection": selection,
                "selection_errors": selection_errors,
            }
        return {
            "status": "verified",
            "scope": "set",
            "targets": targets,
            "target_count": len(targets),
            "selection": selection,
            "selection_errors": selection_errors,
        }

    # Retrieve node.
    async def get_node(
        self, node_id: str, generation: str = "current"
    ) -> dict[str, Any] | None:
        if generation in {"", "current", "latest"}:
            snapshot = (
                await self._refresh_graph_snapshot()
                if hasattr(self, "_graph_snapshot_lock") else None
            )
            if snapshot is not None:
                node = snapshot.nodes_by_id.get(str(node_id))
                return copy.deepcopy(node) if node is not None else None
            graph = await self.get_graph()
            if graph is None:
                return None
            return next((dict(node) for node in graph.get("nodes", [])
                         if str(node.get("id")) == str(node_id)), None)
        selected = generation
        if not selected:
            return None
        if not collector_source_enabled("redis"):
            return None
        raw = await self.redis.get(
            self._key("generation", selected, "node", str(node_id))
        )
        return json.loads(raw) if raw else None

    @staticmethod
    def _host_identity_index(
        graph: Mapping[str, Any],
    ) -> dict[str, dict[str, set[str]]]:
        """Return exact identity values indexed by canonical host node id.

        The graph is the source of truth for host membership.  Interface IP/MAC
        facts are joined through ``part_of`` rather than treated as standalone
        assets, so one multi-homed host resolves to one identity.
        """

        hosts = {
            str(node.get("id")): node
            for node in graph.get("nodes", [])
            if isinstance(node, Mapping) and node.get("type") == "host"
        }
        identities = {
            node_id: {"names": set(), "ips": set(), "macs": set()} for node_id in hosts
        }
        for node_id, node in hosts.items():
            values = [node.get("name"), *node.get("aliases", [])]
            attributes = node.get("attributes")
            if isinstance(attributes, Mapping):
                values.extend(
                    (
                        attributes.get("address"),
                        attributes.get("ansible_host"),
                        *(
                            attributes.get("addresses", [])
                            if isinstance(attributes.get("addresses"), list)
                            else []
                        ),
                    )
                )
                identity = attributes.get("identity")
                if isinstance(identity, Mapping):
                    identities[node_id]["macs"].update(
                        mac
                        for value in identity.get("macs", []) or []
                        if (mac := normalize_mac(value))
                    )
            for value in values:
                text = str(value or "").strip().rstrip(".")
                if not text:
                    continue
                identities[node_id]["names"].add(text.casefold())
                if address := normalize_ipv4(text):
                    identities[node_id]["ips"].add(address)
        owners = {
            str(edge.get("from")): str(edge.get("to"))
            for edge in graph.get("edges", [])
            if isinstance(edge, Mapping) and edge.get("relation") == "part_of"
        }
        for node in graph.get("nodes", []):
            if not isinstance(node, Mapping) or node.get("type") != "interface":
                continue
            owner = owners.get(str(node.get("id")))
            if owner not in identities:
                continue
            attributes = node.get("attributes")
            if not isinstance(attributes, Mapping):
                continue
            if mac := normalize_mac(attributes.get("mac")):
                identities[owner]["macs"].add(mac)
            for value in (
                attributes.get("ipv4"),
                attributes.get("addresses"),
            ):
                identities[owner]["ips"].update(addresses_from_interface(value))
        return identities

    @staticmethod
    async def _resolve_dns_ipv4(name: str) -> set[str]:
        """Resolve a qualified DNS name within a short, fail-closed budget.

        DNS is only a bridge to a topology identity that is already confirmed by
        Check_MK and inventory evidence.  It can never create a new target.
        """

        try:
            records = await asyncio.wait_for(
                asyncio.to_thread(
                    socket.getaddrinfo,
                    name,
                    None,
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                ),
                timeout=0.75,
            )
        except (OSError, TimeoutError):
            return set()
        return {
            address
            for *_, sockaddr in records
            if isinstance(sockaddr, tuple)
            and (address := normalize_ipv4(sockaddr[0])) is not None
        }

    @staticmethod
    def _is_authoritative_host(node: Mapping[str, Any]) -> bool:
        """Return whether the normalizer admitted this host as an asset.

        Monitoring ownership is deliberately independent from identity. A
        baseline-inventory host or a fingerprint-verified host remains a valid
        target even when Check_MK marks it disabled or does not configure it.
        """

        attributes = node.get("attributes")
        attributes = attributes if isinstance(attributes, Mapping) else {}
        identity = attributes.get("identity")
        if isinstance(identity, Mapping):
            return str(identity.get("status") or "") in {"declared", "verified"}
        # Backward-compatible read for retained pre-v3 generations.
        return "checkmk_livestatus" in node.get("sources", []) and not bool(
            attributes.get("unaccounted")
        )

    # Build the host reference key from value and kind.
    @staticmethod
    def _host_reference_key(value: object, kind: str = "") -> str:
        requested = str(value or "").strip()
        address = normalize_ipv4(requested)
        if kind == "ipv4" or address:
            return address or ""
        mac = normalize_mac(requested)
        if kind == "mac" or mac:
            return mac or ""
        return requested.rstrip(".").casefold()

    # Build host identity snapshot.
    def _build_host_identity_snapshot(
        self,
        generation: str,
        graph: Mapping[str, Any],
    ) -> _HostIdentitySnapshot:
        nodes = {
            str(node.get("id")): node
            for node in graph.get("nodes", [])
            if isinstance(node, Mapping)
            and node.get("type") == "host"
            and self._is_authoritative_host(node)
        }
        cached = getattr(self, "_graph_snapshot", None)
        identities = (
            cached.identities if cached is not None and cached.graph is graph
            else self._host_identity_index(graph)
        )
        references: dict[str, set[str]] = defaultdict(set)
        reference_kinds: dict[str, str] = {}
        canonical_names: dict[str, str] = {}
        for node_id, node in nodes.items():
            canonical_names[node_id] = str(node.get("name") or node_id)
            values = identities.get(node_id, {})
            for collection, kind in (
                ("names", "name"),
                ("ips", "ipv4"),
                ("macs", "mac"),
            ):
                for value in values.get(collection, set()):
                    key = self._host_reference_key(value, kind)
                    if not key:
                        continue
                    references[key].add(node_id)
                    reference_kinds.setdefault(key, kind)
        return _HostIdentitySnapshot(
            generation=generation,
            references={
                key: tuple(sorted(node_ids)) for key, node_ids in references.items()
            },
            reference_kinds=reference_kinds,
            canonical_names=canonical_names,
            authoritative_host_count=len(nodes),
        )

    # Produce host identity snapshot for for versioned topology queries.
    async def _host_identity_snapshot_for(
        self, generation: str = "current"
    ) -> _HostIdentitySnapshot | None:
        selected = str(generation or "current")
        graph: Mapping[str, Any] | None = None
        if selected in {"", "current", "latest"}:
            # Normal repositories share the periodically refreshed in-memory
            # graph with the identity index.  A small number of compatibility
            # callers construct the repository without __init__; preserve the
            # original current-generation lookup for those callers as well.
            if hasattr(self, "_graph_snapshot") and hasattr(
                self, "_graph_snapshot_lock"
            ):
                graph_snapshot = await self._refresh_graph_snapshot()
                if graph_snapshot is not None:
                    selected = graph_snapshot.generation
                    graph = graph_snapshot.graph
                else:
                    selected = ""
            else:
                selected = await self.current_generation() or ""
        if not selected:
            return None
        cached = self._host_identity_snapshot
        if cached is not None and cached.generation == selected:
            return cached
        async with self._host_identity_snapshot_lock:
            cached = self._host_identity_snapshot
            if cached is not None and cached.generation == selected:
                return cached
            graph = graph or await self.get_graph(selected)
            if not graph:
                return None
            snapshot = self._build_host_identity_snapshot(selected, graph)
            self._host_identity_snapshot = snapshot
            return snapshot

    async def find_host_references(
        self, text: str, generation: str = "current"
    ) -> dict[str, Any]:
        """Find exact authoritative host references before NLP tokenization.

        The returned source spans remain independent of SpaCy/Stanza token
        boundaries.  An ambiguous alias is retained so a matched action can
        enter its deterministic clarification branch rather than being
        mistaken for ordinary conversation.
        """

        snapshot = await self._host_identity_snapshot_for(generation)
        if snapshot is None:
            candidates = host_selector_spans(text)
            return {
                "status": "unavailable",
                "error": "host_identity_index_unavailable",
                "references": [],
                "identifier_like_count": sum(
                    int(
                        item.kind != "name"
                        or any(character.isdigit() for character in item.text)
                        or "." in item.text
                        or "-" in item.text
                    )
                    for item in candidates
                ),
                "authoritative_host_count": 0,
            }
        references: list[dict[str, Any]] = []
        for span in host_selector_spans(text):
            key = self._host_reference_key(span.text, span.kind)
            host_ids = snapshot.references.get(key, ())
            if not host_ids:
                continue
            references.append(
                {
                    "status": "unique" if len(host_ids) == 1 else "ambiguous",
                    "start": span.start,
                    "end": span.end,
                    "text": span.text,
                    "normalized_reference": key,
                    "reference_type": snapshot.reference_kinds.get(key, span.kind),
                    "asset_ids": list(host_ids),
                    "canonical_names": [
                        snapshot.canonical_names[node_id] for node_id in host_ids
                    ],
                }
            )
        return {
            "status": "matched" if references else "not_found",
            "generation": snapshot.generation,
            "references": references,
            "authoritative_host_count": snapshot.authoritative_host_count,
        }

    async def is_known_host_reference(
        self, selector: str, generation: str = "current"
    ) -> bool:
        """Check whether an exact selector identifies one authoritative host.

        This bounded lookup is used only as an NLP slot type guard.  It does
        not perform DNS, load hardware documents, return canonical details or
        create evidence.  Full identity verification remains the action
        resolver's responsibility after routing.
        """

        requested = str(selector or "").strip()
        if not requested:
            return False
        snapshot = await self._host_identity_snapshot_for(generation)
        if snapshot is None:
            return False
        return (
            len(snapshot.references.get(self._host_reference_key(requested), ())) == 1
        )

    async def resolve_host_identity(
        self, selector: str, generation: str = "current"
    ) -> dict[str, Any]:
        """Resolve a host name, DNS alias, IPv4/CIDR or MAC to one host.

        The normalizer owns the returned canonical asset name. A qualified DNS
        name may be resolved only to join it to an already authoritative
        topology identity; a DNS answer alone never becomes a tool target.
        """

        snapshot = (
            await self._refresh_graph_snapshot()
            if generation in {"", "current", "latest"}
            and hasattr(self, "_graph_snapshot_lock") else None
        )
        graph = snapshot.graph if snapshot is not None else await self.get_graph(generation)
        requested = str(selector or "").strip()
        if not graph or not requested:
            return {
                "status": "not_found",
                "error": "host_identity_not_found",
                "query": requested,
            }
        normalized_ip = normalize_ipv4(requested)
        normalized_mac = normalize_mac(requested)
        normalized_name = requested.rstrip(".").casefold()
        identities = snapshot.identities if snapshot is not None else self._host_identity_index(graph)
        matched: dict[str, set[str]] = defaultdict(set)
        for node_id, values in identities.items():
            if normalized_ip and normalized_ip in values["ips"]:
                matched[node_id].add("ipv4")
            if normalized_mac and normalized_mac in values["macs"]:
                matched[node_id].add("mac")
            if normalized_name and normalized_name in values["names"]:
                matched[node_id].add("name")
        nodes = {
            str(node.get("id")): node
            for node in graph.get("nodes", [])
            if isinstance(node, Mapping) and node.get("type") == "host"
        }

        dns_addresses: set[str] = set()
        if (not normalized_ip and not normalized_mac and "." in normalized_name
                and collector_source_enabled("network_discovery")):
            dns_addresses = await self._resolve_dns_ipv4(normalized_name)
            for node_id, values in identities.items():
                if dns_addresses.intersection(values["ips"]):
                    matched[node_id].add("dns_ipv4")

        # Nmap can observe a secondary address before it is joined to the
        # canonical host, producing an unaccounted host node.  Its IP/MAC is
        # useful evidence, but it must not compete with a Check_MK-owned host.
        # Join that observation to a matching authoritative identity instead.
        for node_id in list(matched):
            node = nodes.get(node_id)
            if not node or not bool(node.get("attributes", {}).get("unaccounted")):
                continue
            for candidate_id, values in identities.items():
                if candidate_id == node_id:
                    continue
                if identities[node_id]["ips"].intersection(values["ips"]):
                    matched[candidate_id].add("linked_ipv4")
                if identities[node_id]["macs"].intersection(values["macs"]):
                    matched[candidate_id].add("linked_mac")

        authoritative = [
            node_id
            for node_id in matched
            if node_id in nodes and self._is_authoritative_host(nodes[node_id])
        ]
        if len(authoritative) != 1:
            if not authoritative and len(matched) <= 1:
                return {
                    "status": "not_found",
                    "error": "host_identity_not_authoritative",
                    "query": requested,
                }
            candidates = sorted(
                str(nodes[node_id].get("name"))
                for node_id in (authoritative or matched)
                if node_id in nodes
            )
            return {
                "status": "ambiguous",
                "error": "host_identity_ambiguous",
                "query": requested,
                "candidates": candidates,
            }
        node_id = authoritative[0]
        node = nodes[node_id]
        attributes = node.get("attributes")
        attributes = attributes if isinstance(attributes, Mapping) else {}
        canonical_name = str(node.get("name") or "").strip()
        hardware = await self._hardware_document(node_id) or {}
        hardware_host = hardware.get("host")
        hardware_host = hardware_host if isinstance(hardware_host, Mapping) else {}
        inventory_name = str(
            attributes.get("ansible_inventory_name")
            or hardware.get("collector_host")
            or ""
        ).strip()
        if not inventory_name:
            for value in [hardware_host.get("name"), *hardware_host.get("aliases", [])]:
                candidate = str(value or "").strip()
                if candidate:
                    inventory_name = candidate
                    break
        if not inventory_name and "ansible_inventory" in node.get("sources", []):
            # Generations written before ansible_inventory_name was introduced
            # still fail closed in resolve_inventory_ssh_target if the canonical
            # Check_MK name is not an exact inventory host.
            inventory_name = canonical_name
        return {
            "status": "verified",
            "canonical_name": canonical_name,
            "asset_id": node_id,
            "matched": {"selector": requested, "kinds": sorted(matched[node_id])},
            "locators": {
                "checkmk_host": canonical_name
                if "checkmk_livestatus" in node.get("sources", [])
                else "",
                "inventory_host": inventory_name,
                "address": str(attributes.get("address") or ""),
            },
            "identity": {
                "aliases": sorted(
                    {
                        *identities[node_id]["names"],
                        *(
                            {normalized_name}
                            if "dns_ipv4" in matched[node_id]
                            else set()
                        ),
                    }
                ),
                "ipv4": sorted(identities[node_id]["ips"]),
                "macs": sorted(identities[node_id]["macs"]),
                # Published so a connection can confirm which machine answered.
                # Published so a connection can confirm which machine answered.
                "product_uuid": _node_product_uuid(nodes.get(node_id)),
                "fingerprint": (
                    (attributes.get("identity") or {}).get("fingerprint")
                    if isinstance(attributes.get("identity"), Mapping)
                    else None
                ),
            },
        }

    async def resolve_host_identity_from_text(
        self, text: str, generation: str = "current"
    ) -> dict[str, Any]:
        """Resolve exactly one known host identity explicitly mentioned in text."""

        verified: dict[str, dict[str, Any]] = {}
        ambiguous: list[dict[str, Any]] = []
        for selector in host_selector_tokens(text):
            resolved = await self.resolve_host_identity(selector, generation)
            if resolved.get("status") == "verified":
                verified[str(resolved.get("asset_id"))] = resolved
            elif resolved.get("status") == "ambiguous":
                ambiguous.append(resolved)
        if len(verified) == 1:
            return next(iter(verified.values()))
        if len(verified) > 1:
            return {
                "status": "ambiguous",
                "error": "multiple_host_identities_in_request",
                "candidates": sorted(
                    str(value.get("canonical_name")) for value in verified.values()
                ),
            }
        if ambiguous:
            return ambiguous[0]
        return {"status": "not_found", "error": "target_not_identified"}

    async def host_card(
        self, query: str, generation: str = "current"
    ) -> dict[str, Any] | None:
        """Assemble the complete broker-facing card for one host.

        Reads the graph node, the stored hardware document and the stored
        Check_MK service states. A missing part becomes a stated gap in the
        card rather than a thinner card, so completeness stays countable.
        """
        if generation in {"current", "latest", ""} and hasattr(self, "_host_card_snapshot_lock"):
            await self.refresh_host_cards()
            snapshot = self._host_card_snapshot
            if snapshot is not None and query in snapshot.cards:
                return copy.deepcopy(snapshot.cards[query])
        if not collector_source_enabled("redis"):
            return None
        node = await self.resolve_asset(query, generation)
        if node is None or node.get("type") != "host":
            return None
        if generation in {"current", "latest", ""}:
            snapshot = self._host_card_snapshot
            name = str(node.get("name") or "")
            if snapshot is not None and name in snapshot.cards:
                return copy.deepcopy(snapshot.cards[name])
        host = str(node.get("name") or "")
        document = await self.get_hardware_inventory(
            host, section="all", generation=generation
        )
        facts = None
        if isinstance(document, Mapping):
            stored = document.get("facts")
            if isinstance(stored, Mapping):
                facts = dict(stored)
        return build_host_card(
            node,
            facts=facts,
            services=await self.get_host_services(host),
            retired_zones=self.settings.retired_dns_zones,
        )

    async def planning_host_cards(
        self, hosts: Sequence[str], generation: str = "current"
    ) -> dict[str, dict[str, Any]]:
        """Build fetch-capability cards with one graph and one service read.

        Full passports include large hardware documents. Planning semantic
        fallbacks needs the graph's platform/probes and Check_MK service paths,
        not copies of the already queried hardware facts for every host.
        """
        selected = tuple(dict.fromkeys(str(host).strip() for host in hosts if str(host).strip()))
        if not selected:
            return {}
        if generation in {"current", "latest", ""} and hasattr(self, "_host_card_snapshot_lock"):
            await self.refresh_host_cards()
            snapshot = self._host_card_snapshot
            if snapshot is not None:
                return {host: copy.deepcopy(snapshot.cards[host]) for host in selected
                        if host in snapshot.cards}
        if not collector_source_enabled("redis"):
            return {}
        graph = await self.get_graph(generation)
        if not graph:
            return {}
        nodes = {
            str(node.get("name") or ""): node
            for node in graph.get("nodes", [])
            if isinstance(node, Mapping) and node.get("type") == "host"
        }
        available = [host for host in selected if host in nodes]
        if not available:
            return {}
        raw_services = await self.redis.mget(
            [self._key("services", "current", host) for host in available]
        )
        cards: dict[str, dict[str, Any]] = {}
        for host, raw in zip(available, raw_services, strict=True):
            services = None
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        services = parsed
                except (TypeError, ValueError):
                    pass
            cards[host] = build_host_card(
                nodes[host],
                services=services,
                retired_zones=self.settings.retired_dns_zones,
            )
        return cards

    async def fleet_host_passports(
        self, generation: str = "current"
    ) -> list[dict[str, Any]]:
        """Build complete passports for every host in one graph generation."""

        if generation in {"current", "latest", ""}:
            await self.refresh_host_cards()
            snapshot = self._host_card_snapshot
            if snapshot is not None:
                return [copy.deepcopy(snapshot.cards[host]) for host in sorted(snapshot.cards)]
        graph = await self.get_graph(generation)
        if not graph:
            return []
        passports: list[dict[str, Any]] = []
        for node in sorted(
            (
                item
                for item in graph.get("nodes", [])
                if isinstance(item, Mapping) and item.get("type") == "host"
            ),
            key=lambda item: str(item.get("name") or item.get("id")),
        ):
            document = await self._hardware_document(str(node.get("id") or ""))
            stored_facts = (document or {}).get("facts")
            facts = dict(stored_facts) if isinstance(stored_facts, Mapping) else None
            passports.append(
                build_host_card(
                    node,
                    facts=facts,
                    services=await self.get_host_services(str(node.get("name") or "")),
                    retired_zones=self.settings.retired_dns_zones,
                )
            )
        return passports

    # Resolve asset.
    async def resolve_asset(
        self, query: str, generation: str = "current"
    ) -> dict[str, Any] | None:
        host = await self.resolve_host_identity(query, generation)
        if host.get("status") == "verified":
            node = await self.get_node(str(host["asset_id"]), generation)
            if node is not None:
                return node
        graph = await self.get_graph(generation)
        if not graph:
            return None
        needle = str(query).strip().lower()
        exact: list[dict[str, Any]] = []
        partial: list[dict[str, Any]] = []
        for node in graph.get("nodes", []):
            values = [
                str(node.get("id", "")),
                str(node.get("name", "")),
                *map(str, node.get("aliases", [])),
            ]
            lowered = [value.lower() for value in values]
            if needle in lowered:
                exact.append(node)
            elif any(needle in value for value in lowered):
                partial.append(node)
        matches = exact or partial
        return matches[0] if len(matches) == 1 else None

    # Resolve asset compact.
    async def resolve_asset_compact(
        self, query: str, generation: str = "current"
    ) -> dict[str, Any] | None:
        node = await self.resolve_asset(query, generation)
        return compact_node(node) if node else None

    # Search for the requested value.
    async def search(
        self,
        query: str,
        *,
        node_types: Iterable[str] = (),
        limit: int = 20,
        generation: str = "current",
    ) -> list[dict[str, Any]]:
        graph = await self.get_graph(generation)
        if not graph:
            return []
        allowed = set(node_types)
        needle = str(query).strip().lower()
        bounded = max(1, min(int(limit), 100))
        matches: list[dict[str, Any]] = []
        for node in graph.get("nodes", []):
            if allowed and node.get("type") not in allowed:
                continue
            haystack = " ".join(
                [
                    str(node.get("id", "")),
                    str(node.get("name", "")),
                    *map(str, node.get("aliases", [])),
                ]
            ).lower()
            if needle in haystack:
                matches.append(node)
                if len(matches) >= bounded:
                    break
        return matches

    # Search for compact.
    async def search_compact(
        self,
        query: str,
        *,
        node_types: Iterable[str] = (),
        limit: int = 20,
        generation: str = "current",
    ) -> list[dict[str, Any]]:
        nodes = await self.search(
            query,
            node_types=node_types,
            limit=limit,
            generation=generation,
        )
        return [compact_node(node) for node in nodes]

    async def host_identity_catalog(
        self,
        limit: int = 500,
        *,
        generation: str = "current",
    ) -> list[dict[str, Any]]:
        """Return stable canonical host names grouped with aliases and IPv4s."""

        graph = await self.get_graph(generation)
        if not graph:
            return []
        identities = self._host_identity_index(graph)
        hosts = sorted(
            (
                node
                for node in graph.get("nodes", [])
                if isinstance(node, Mapping) and node.get("type") == "host"
            ),
            key=lambda node: str(node.get("name") or node.get("id") or "").casefold(),
        )
        bounded = max(1, min(int(limit), 500))
        catalog: list[dict[str, Any]] = []
        for node in hosts[:bounded]:
            node_id = str(node.get("id") or "")
            name = str(node.get("name") or node_id).strip()
            identity = identities.get(
                node_id,
                {"names": set(), "ips": set(), "macs": set()},
            )
            aliases = {
                str(value).strip().rstrip(".")
                for value in node.get("aliases", [])
                if str(value).strip()
            }
            aliases.update(
                str(value).strip().rstrip(".")
                for value in identity["names"]
                if str(value).strip() and normalize_ipv4(value) is None
            )
            aliases = {
                value for value in aliases if value.casefold() != name.casefold()
            }
            catalog.append(
                {
                    "name": name,
                    "aliases": sorted(aliases, key=str.casefold),
                    "ips": sorted(identity["ips"]),
                }
            )
        return catalog

    async def network_identity_catalog(
        self,
        limit: int = 100,
        *,
        generation: str = "current",
    ) -> list[dict[str, Any]]:
        """Return configured canonical networks for request understanding."""

        graph = await self.get_graph(generation)
        if not graph:
            return []
        bounded = max(1, min(int(limit), 500))
        result: list[dict[str, Any]] = []
        for node in sorted(
            (
                item
                for item in graph.get("nodes", [])
                if isinstance(item, Mapping) and item.get("type") == "network"
            ),
            key=lambda item: str(
                (item.get("attributes") or {}).get("network_id")
                or item.get("name")
                or ""
            ).casefold(),
        )[:bounded]:
            attributes = node.get("attributes")
            attributes = attributes if isinstance(attributes, Mapping) else {}
            result.append(
                {
                    "id": str(attributes.get("network_id") or node.get("name") or ""),
                    "name": str(node.get("name") or ""),
                    "cidr": str(attributes.get("cidr") or ""),
                    "role_hint": attributes.get("role_hint"),
                    "dns_servers": list(attributes.get("dns_servers") or []),
                }
            )
        return result

    # List hosts.
    async def list_hosts(
        self,
        limit: int = 500,
        *,
        compact: bool = True,
        generation: str = "current",
    ) -> list[dict[str, Any]]:
        graph = await self.get_graph(generation)
        if not graph:
            return []
        bounded = max(1, min(int(limit), 500))
        hosts = sorted(
            (
                node
                for node in graph.get("nodes", [])
                if node.get("type") == "host"
            ),
            key=lambda node: str(node.get("name") or node.get("id") or "").casefold(),
        )[:bounded]
        return [compact_node(node) for node in hosts] if compact else hosts

    # Retrieve unaccounted.
    async def get_unaccounted(self, limit: int = 100) -> list[dict[str, Any]]:
        graph = await self.get_graph()
        if not graph:
            return []
        bounded = max(1, min(int(limit), 500))
        return [
            node
            for node in graph.get("nodes", [])
            if node.get("type") == "host"
            and bool(node.get("attributes", {}).get("unaccounted"))
        ][:bounded]

    # Retrieve unaccounted compact.
    async def get_unaccounted_compact(self, limit: int = 100) -> list[dict[str, Any]]:
        return [compact_node(node) for node in await self.get_unaccounted(limit)]

    async def get_unresolved_observation_summary(self) -> dict[str, Any]:
        """Report raw observations withheld from the canonical asset graph."""

        graph = await self.get_graph()
        if not graph:
            return {"error": "topology_unavailable"}
        normalization = graph.get("normalization")
        normalization = normalization if isinstance(normalization, Mapping) else {}
        unresolved = normalization.get("unresolved_observations")
        unresolved = unresolved if isinstance(unresolved, Mapping) else {}
        return {
            "generation": graph.get("generation"),
            "canonical_host_nodes_created": 0,
            "storage": "source_scoped_raw",
            "counts": {
                str(key): value
                for key, value in unresolved.items()
                if key != "storage"
            },
        }

    # Retrieve neighbors.
    async def get_neighbors(
        self,
        node_id: str,
        *,
        relations: Iterable[str] = (),
        direction: str = "both",
        generation: str = "current",
    ) -> dict[str, Any]:
        selected = generation
        if generation in {"", "current", "latest"}:
            selected = await self.current_generation() or ""
        graph = await self.get_graph(selected)
        if not graph:
            return {"node": None, "nodes": [], "edges": []}
        allowed = set(relations)
        edges = []
        neighbor_ids: set[str] = set()
        for edge in graph.get("edges", []):
            if allowed and edge.get("relation") not in allowed:
                continue
            outgoing = edge.get("from") == node_id
            incoming = edge.get("to") == node_id
            if (direction in {"both", "out"} and outgoing) or (
                direction in {"both", "in"} and incoming
            ):
                edges.append(edge)
                neighbor_ids.add(str(edge["to"] if outgoing else edge["from"]))
        by_id = {str(node["id"]): node for node in graph.get("nodes", [])}
        return {
            "node": by_id.get(node_id),
            "nodes": [by_id[item] for item in sorted(neighbor_ids) if item in by_id],
            "edges": edges,
        }

    # Retrieve subgraph.
    async def get_subgraph(
        self,
        node_id: str,
        *,
        depth: int = 1,
        relations: Iterable[str] = (),
        causal_only: bool = False,
        reverse: bool = False,
    ) -> dict[str, Any]:
        graph = await self.get_graph()
        if not graph:
            return {"nodes": [], "edges": [], "truncated": False}
        bounded_depth = max(1, min(int(depth), self.settings.max_query_depth))
        allowed = set(relations)
        max_nodes = self.settings.max_query_nodes
        max_edges = self.settings.max_query_edges
        by_id = {str(node["id"]): node for node in graph.get("nodes", [])}
        queue: deque[tuple[str, int]] = deque([(node_id, 0)])
        visited = {node_id}
        selected_edges: dict[str, dict[str, Any]] = {}
        while queue and len(visited) < max_nodes and len(selected_edges) < max_edges:
            current, level = queue.popleft()
            if level >= bounded_depth:
                continue
            for edge in graph.get("edges", []):
                if causal_only and not edge.get("causal"):
                    continue
                if allowed and edge.get("relation") not in allowed:
                    continue
                if reverse:
                    match, target = edge.get("to") == current, str(edge.get("from"))
                else:
                    match, target = edge.get("from") == current, str(edge.get("to"))
                    # A neighborhood is a structural view, not a causal walk.
                    # Include incoming membership/ownership edges as well so a
                    # network can expose hosts connected as host -> network.
                    if not match:
                        match, target = edge.get("to") == current, str(edge.get("from"))
                if not match:
                    continue
                selected_edges[str(edge["id"])] = edge
                if target not in visited and len(visited) < max_nodes:
                    visited.add(target)
                    queue.append((target, level + 1))
                if len(selected_edges) >= max_edges:
                    break
        return {
            "generation": graph.get("generation"),
            "root": node_id,
            "depth": bounded_depth,
            "nodes": [by_id[item] for item in sorted(visited) if item in by_id],
            "edges": list(selected_edges.values()),
            "truncated": len(visited) >= max_nodes or len(selected_edges) >= max_edges,
        }

    # Retrieve subgraph compact.
    async def get_subgraph_compact(
        self,
        node_id: str,
        *,
        depth: int = 1,
        relations: Iterable[str] = (),
        causal_only: bool = False,
        reverse: bool = False,
    ) -> dict[str, Any]:
        graph = await self.get_subgraph(
            node_id,
            depth=depth,
            relations=relations,
            causal_only=causal_only,
            reverse=reverse,
        )
        return compact_graph(graph)

    # Retrieve blast radius.
    async def get_blast_radius(self, node_id: str, depth: int = 3) -> dict[str, Any]:
        # Reverse traversal over explicit causal relations only. Check_MK parents
        # and LLDP links are deliberately not proof of causality.
        return await self.get_subgraph(
            node_id, depth=depth, causal_only=True, reverse=True
        )

    # Retrieve blast radius compact.
    async def get_blast_radius_compact(
        self, node_id: str, depth: int = 3
    ) -> dict[str, Any]:
        return compact_graph(await self.get_blast_radius(node_id, depth))

    # Produce diff previous for versioned topology queries.
    async def diff_previous(self) -> dict[str, Any]:
        generations = await self.redis.lrange(self._key("generations"), 0, 1)
        if len(generations) < 2:
            return {"available": False, "reason": "no_previous_generation"}
        current = await self.get_graph(str(generations[0]))
        previous = await self.get_graph(str(generations[1]))
        if not current or not previous:
            return {"available": False, "reason": "generation_expired"}
        current_nodes = {item["id"]: item for item in current.get("nodes", [])}
        previous_nodes = {item["id"]: item for item in previous.get("nodes", [])}
        current_edges = {item["id"]: item for item in current.get("edges", [])}
        previous_edges = {item["id"]: item for item in previous.get("edges", [])}
        return {
            "available": True,
            "from_generation": previous.get("generation"),
            "to_generation": current.get("generation"),
            "nodes_added": [
                current_nodes[key]
                for key in sorted(current_nodes.keys() - previous_nodes.keys())
            ],
            "nodes_removed": [
                previous_nodes[key]
                for key in sorted(previous_nodes.keys() - current_nodes.keys())
            ],
            "edges_added": [
                current_edges[key]
                for key in sorted(current_edges.keys() - previous_edges.keys())
            ],
            "edges_removed": [
                previous_edges[key]
                for key in sorted(previous_edges.keys() - current_edges.keys())
            ],
        }

    # Produce diff previous compact for versioned topology queries.
    async def diff_previous_compact(
        self, *, offset: int = 0, limit: int = 100
    ) -> dict[str, Any]:
        return compact_diff(
            await self.diff_previous(),
            offset=max(0, int(offset)),
            limit=max(1, min(int(limit), 500)),
        )

    # Save run.
    async def save_run(self, run_id: str, value: Mapping[str, Any]) -> None:
        await self.redis.set(
            self._key("run", run_id),
            json.dumps(dict(value), ensure_ascii=False, default=str),
            ex=self.settings.generation_ttl_seconds,
        )
        await self.redis.set(
            self._key("run", "latest"),
            run_id,
            ex=self.settings.generation_ttl_seconds,
        )

    async def save_observation(
        self, run_id: str, source: str, value: Mapping[str, Any]
    ) -> None:
        """Persist a normalized, source-scoped observation for audit/recompile."""
        await self.redis.set(
            self._key("observation", run_id, source),
            json.dumps(dict(value), ensure_ascii=False, default=str),
            ex=self.settings.observation_ttl_seconds,
        )

    async def get_observation(self, run_id: str, source: str) -> dict[str, Any] | None:
        """Load one collector-owned observation for deterministic recompilation."""

        raw = await self.redis.get(self._key("observation", run_id, source))
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return value if isinstance(value, dict) else None

    async def delete_run_artifacts(self, run_id: str) -> None:
        """Delete one incomplete run and all source observations it produced."""
        selected = str(run_id).strip()
        if not selected:
            return
        keys = [self._key("run", selected)]
        async for key in self.redis.scan_iter(
            match=self._key("observation", selected, "*")
        ):
            keys.append(str(key))
        if await self.redis.get(self._key("run", "latest")) == selected:
            keys.append(self._key("run", "latest"))
        await self.redis.delete(*keys)

    async def cleanup_incomplete_runs(self) -> list[str]:
        """Remove abandoned queued/running runs and their observations."""
        incomplete = {"queued", "running"}
        removed: list[str] = []
        async for key in self.redis.scan_iter(match=self._key("run", "*")):
            run_id = str(key).rsplit(":", 1)[-1]
            if run_id == "latest":
                continue
            raw = await self.redis.get(str(key))
            if not raw:
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                record = {}
            if str(record.get("state", "")).lower() not in incomplete:
                continue
            await self.delete_run_artifacts(run_id)
            removed.append(run_id)
        return sorted(removed)

    async def save_state_overlay(self, value: Mapping[str, Any]) -> None:
        """Store volatile monitoring state outside the structural graph."""
        await self.redis.set(
            self._key("state", "current"),
            json.dumps(dict(value), ensure_ascii=False, default=str),
            ex=300,
        )

    async def get_state_overlay(self) -> dict[str, Any] | None:
        """Return the short-lived monitoring overlay for the canonical graph."""

        raw = await self.redis.get(self._key("state", "current"))
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return value if isinstance(value, dict) else None

    # Retrieve run.
    async def get_run(self, run_id: str = "latest") -> dict[str, Any] | None:
        selected = run_id
        if run_id in {"", "latest"}:
            selected = await self.redis.get(self._key("run", "latest")) or ""
        if not selected:
            return None
        raw = await self.redis.get(self._key("run", str(selected)))
        return json.loads(raw) if raw else None
