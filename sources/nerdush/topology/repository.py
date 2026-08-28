from __future__ import annotations

import json
from collections import deque
from collections.abc import Iterable, Mapping
from typing import Any

from nerdush.config import TopologySettings

from .hardware import select_hardware_section
from .projection import compact_diff, compact_graph, compact_node


class TopologyRepository:
    """Versioned Redis topology with bounded graph queries.

    A complete generation is written first and the ``current`` pointer is moved
    only after validation.  Versioned node/edge documents and relation-specific
    adjacency sets make tool queries independent from the monolithic export.
    """

    def __init__(self, redis_client: Any, settings: TopologySettings) -> None:
        self.redis = redis_client
        self.settings = settings
        self.prefix = settings.redis_prefix.rstrip(":")

    def _key(self, *parts: str) -> str:
        return ":".join((self.prefix, *parts))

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
        pipe.lpush(self._key("generations"), generation)
        pipe.ltrim(self._key("generations"), 0, self.settings.retained_generations - 1)
        pipe.set(self._key("current"), generation)
        await pipe.execute()
        await self.cleanup_unretained_generations()
        await self.enforce_observation_ttl()
        return generation

    async def current_generation(self) -> str | None:
        value = await self.redis.get(self._key("current"))
        return str(value) if value else None

    async def get_graph(self, generation: str = "current") -> dict[str, Any] | None:
        selected = generation
        if generation in {"", "current", "latest"}:
            selected = await self.current_generation() or ""
        if not selected:
            return None
        raw = await self.redis.get(self._key("generation", selected, "graph"))
        return json.loads(raw) if raw else None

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
                    summary.get("fact_count")
                    if isinstance(summary, Mapping)
                    else None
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
            )

    async def list_hardware_inventory(
        self, limit: int = 500, generation: str = "current"
    ) -> dict[str, Any]:
        selected = generation
        if generation in {"", "current", "latest"}:
            selected = await self.current_generation() or ""
        if not selected:
            return {"generation": None, "hosts": [], "count": 0}
        raw = await self.redis.get(self._key("hardware", "current", "index"))
        if not raw:
            raw = await self.redis.get(
                self._key("generation", selected, "hardware", "index")
            )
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
                    steps.get("ansible_facts", {})
                    if isinstance(steps, Mapping)
                    else {}
                ),
                "hardware_inventory": (
                    steps.get("hardware_inventory", {})
                    if isinstance(steps, Mapping)
                    else {}
                ),
            },
        }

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
            selected = await self.current_generation() or ""
        node = await self.resolve_asset(query, selected)
        if not selected or not node or node.get("type") != "host":
            return {
                "error": "hardware_host_not_found_or_ambiguous",
                "query": query,
            }
        raw = await self.redis.get(
            self._key("generation", selected, "hardware", str(node["id"]))
        )
        if not raw:
            raw = await self.redis.get(
                self._key("hardware", "current", str(node["id"]))
            )
        if not raw:
            return {
                "error": "hardware_inventory_unavailable",
                "host": node.get("name"),
                "generation": selected,
            }
        document = json.loads(raw)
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

    async def get_node(
        self, node_id: str, generation: str = "current"
    ) -> dict[str, Any] | None:
        selected = generation
        if generation in {"", "current", "latest"}:
            selected = await self.current_generation() or ""
        if not selected:
            return None
        raw = await self.redis.get(
            self._key("generation", selected, "node", str(node_id))
        )
        return json.loads(raw) if raw else None

    async def resolve_asset(
        self, query: str, generation: str = "current"
    ) -> dict[str, Any] | None:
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

    async def resolve_asset_compact(
        self, query: str, generation: str = "current"
    ) -> dict[str, Any] | None:
        node = await self.resolve_asset(query, generation)
        return compact_node(node) if node else None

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
        hosts = [
            node for node in graph.get("nodes", []) if node.get("type") == "host"
        ][:bounded]
        return [compact_node(node) for node in hosts] if compact else hosts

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

    async def get_unaccounted_compact(
        self, limit: int = 100
    ) -> list[dict[str, Any]]:
        return [compact_node(node) for node in await self.get_unaccounted(limit)]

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
                    if not match and not edge.get("directed"):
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

    async def get_blast_radius(self, node_id: str, depth: int = 3) -> dict[str, Any]:
        # Reverse traversal over explicit causal relations only. Check_MK parents
        # and LLDP links are deliberately not proof of causality.
        return await self.get_subgraph(
            node_id, depth=depth, causal_only=True, reverse=True
        )

    async def get_blast_radius_compact(
        self, node_id: str, depth: int = 3
    ) -> dict[str, Any]:
        return compact_graph(await self.get_blast_radius(node_id, depth))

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

    async def diff_previous_compact(self) -> dict[str, Any]:
        return compact_diff(await self.diff_previous())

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

    async def get_run(self, run_id: str = "latest") -> dict[str, Any] | None:
        selected = run_id
        if run_id in {"", "latest"}:
            selected = await self.redis.get(self._key("run", "latest")) or ""
        if not selected:
            return None
        raw = await self.redis.get(self._key("run", str(selected)))
        return json.loads(raw) if raw else None
