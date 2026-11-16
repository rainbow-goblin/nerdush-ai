"""Publish generation-consistent topology2 resident object graphs."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from threading import Event
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from .build import build, collect
from .catalogue import load_catalogue
from .livestatus import LivestatusReader, build_reader
from .merge import reindex
from .model import Snapshot
from .sources import RawData

if TYPE_CHECKING:
    from nerdush.config import CheckmkSettings, Topology2QuerySettings


logger = logging.getLogger(__name__)
T = TypeVar("T")


class Topology2Unavailable(RuntimeError):
    """A required source failed or no resident graph has been published yet."""


@dataclass(frozen=True, slots=True)
class ResidentGraph:
    """Pin the graph and its capture metadata together for one caller."""

    snapshot: Snapshot
    generation: str
    collected_at: str
    inventory_path: str | None = None


class Topology2Repository:
    """Build once at startup; retain the graph until an explicit successful refresh.

    Each repository lifetime starts with no resident state and collects from
    enabled sources before publishing. No graph/assets are loaded from Redis or
    files. No request or dump recollects static data. Refresh stages a replacement away
    from callers and swaps one reference only after validation. Consumers pin
    their generation before starting. Live observations are read from the monitoring socket on demand.
    """

    def __init__(self, reader: LivestatusReader, query_limits: Topology2QuerySettings | None = None,
                 *, live_enabled: bool = True, check_mk_enabled: bool = True, enricher=None, dns_resolver=None,
                 network_discovery=None) -> None:
        self.reader = reader
        self.query_limits = query_limits
        self.live_enabled = live_enabled
        self.enricher = enricher
        self.dns_resolver = dns_resolver
        self.network_discovery = network_discovery
        self.organization = None
        self.network_domain_id = None
        self.check_mk_enabled = check_mk_enabled
        self._resident: ResidentGraph | None = None
        self._lock = asyncio.Lock()
        self._inventory_paths: set[str] = set()

    @property
    def ready(self) -> bool:
        """Report actual publication rather than mere container construction."""
        return self._resident is not None

    @property
    def snapshot(self) -> Snapshot:
        """Return the same resident graph immediately, with no source queries."""
        return self.capture().snapshot

    def capture(self) -> ResidentGraph:
        """Pin one consistent resident generation for a query or dump."""
        resident = self._resident
        if resident is None:
            raise Topology2Unavailable("topology2 has not completed its startup collection")
        return resident

    async def initialize(self) -> ResidentGraph:
        """Await startup collection once, including concurrent initialization callers."""
        async with self._lock:
            if self._resident is not None:
                return self._resident
            return await self._publish()

    async def refresh(self) -> ResidentGraph:
        """Explicitly replace static data; a failed attempt leaves the resident graph intact."""
        async with self._lock:
            return await self._publish()

    async def refresh_domains(self, *, sources=None) -> ResidentGraph:
        """Refresh selected native domains without recollecting the backbone.

        Use the existing collector registry and publication lock. The previous
        snapshot remains private to pinned callers; host capture metadata and
        connection inventory remain unchanged by an API-domain acquisition.
        """
        async with self._lock:
            previous = self.capture()
            if self.enricher is None:
                return previous
            selected = tuple(source for source, _, _ in self.enricher.registry.phase(
                "domain", self.enricher.settings, sources=sources))
            if not selected:
                return previous
            started = perf_counter()
            generation = f"topology2-{uuid4().hex}"
            cancel = Event()
            logger.info("TOPOLOGY2 domain refresh started sources=%s previous_generation=%s",
                        ",".join(selected), previous.generation)
            try:
                # Keep typed tuple keys, source bindings and connection targets.
                # Skip the derived bundle, which reindex builds once below.
                indexes = previous.snapshot.indexes
                memo = {id(indexes): None} if indexes is not None else {}
                snapshot = await asyncio.to_thread(deepcopy, previous.snapshot, memo)
                await self.enricher.collect_domains(snapshot, previous.snapshot, sources=selected)
                await asyncio.to_thread(reindex, snapshot, self.reader.catalogue.declaration,
                                        cancel=cancel, generation=generation)
            except BaseException:
                cancel.set()
                logger.exception("TOPOLOGY2 domain refresh failed sources=%s retained_generation=%s elapsed_s=%.3f",
                                 ",".join(selected), previous.generation, perf_counter() - started)
                raise
            # collected_at is the backbone capture time used by provenance
            # fallbacks, not the publication time of newer native API fields.
            resident = ResidentGraph(snapshot, generation, previous.collected_at, previous.inventory_path)
            self._resident = resident
            logger.info("TOPOLOGY2 domains refreshed sources=%s generation=%s previous_generation=%s elapsed_s=%.3f",
                        ",".join(selected), generation, previous.generation, perf_counter() - started)
            return resident

    async def rebuild_indexes(self) -> ResidentGraph:
        """Rebuild derived indexes without collecting sources or changing assets.

        Publish a private snapshot shell only after success. Pinned callers keep
        the old shell and its indexes; records and generation metadata are shared.
        """
        async with self._lock:
            previous = self.capture()
            staged = copy(previous.snapshot)
            cancel = Event()
            previous_id = previous.snapshot.indexes.build_id if previous.snapshot.indexes is not None else None
            logger.info("TOPOLOGY2 resident index rebuild started generation=%s previous_build_id=%s", previous.generation, previous_id)
            try:
                await asyncio.to_thread(reindex, staged, self.reader.catalogue.declaration, cancel=cancel,
                                        generation=previous.generation)
            except BaseException:
                cancel.set()
                logger.exception("TOPOLOGY2 resident index rebuild failed retained_generation=%s retained_build_id=%s", previous.generation, previous_id)
                raise
            resident = ResidentGraph(staged, previous.generation, previous.collected_at, previous.inventory_path)
            self._resident = resident
            logger.info("TOPOLOGY2 resident indexes rebuilt generation=%s build_id=%s previous_build_id=%s", resident.generation,
                        staged.indexes.build_id if staged.indexes is not None else None, previous_id)
            return resident

    def resolve_reference(self, selector: str) -> list[str]:
        """Resolve only published topology2 identities and its own indexes."""
        from .normalization import unspecified_address
        if unspecified_address(selector):
            return []
        snapshot = self.snapshot
        key = selector.strip().casefold().rstrip(".")
        if snapshot.indexes is not None:
            from .dns_enrichment import reference_is_current
            bundle = snapshot.indexes
            if bundle.entities is not None:
                try:
                    addresses = bundle.entities.lookup(selector, kind="Host", namespace="reference")
                except ValueError:
                    return []
                assets = {bundle.scopes[path].rows[row][0].asset for path, row in addresses}
            else:
                assets = snapshot.by_reference.get(key, ())
            return sorted(asset for asset in assets
                          if reference_is_current(snapshot.hosts[asset], key,
                              snapshot.connection_targets.get(asset, {}).get("address")))
        matches = {asset for asset, host in snapshot.hosts.items()
                   if key in {asset.casefold(), host.name.casefold(), *(a.casefold() for a in host.aliases)}}
        for index in (snapshot.by_name, snapshot.by_ip, snapshot.by_mac, snapshot.by_serial):
            for reference, assets in index.items():
                if reference.casefold() == key:
                    matches.update(asset for asset in assets if asset in snapshot.hosts)
        return sorted(matches)

    async def resolve_entity_identity(self, selector, *, kind=None, namespace=None, scope=None,
                                      resident=None) -> dict[str, Any]:
        """Resolve an exact ref or typed locators in one captured graph generation.

        Candidates point to canonical rows. Identity does not grant a transport
        target, require Host ancestry or assert absence from unavailable sources.
        """
        if resident is None:
            if not self.ready:
                return {"status": "unavailable", "error": "topology2_unavailable"}
            resident = self.capture()
        return self.resolve_entity_identity_in(resident, selector, kind=kind, namespace=namespace, scope=scope)

    def resolve_entity_identity_in(self, resident, selector, *, kind=None, namespace=None, scope=None):
        """Pure lookup in an explicitly pinned resident; never capture or acquire."""
        bundle = resident.snapshot.indexes
        if bundle is None or bundle.entities is None:
            return {"status": "unavailable", "error": "entity_index_unavailable", "generation": resident.generation}
        try:
            addresses = bundle.entities.lookup(selector, kind=kind, namespace=namespace, scope=scope)
        except (ValueError, TypeError) as exc:
            return {"status": "invalid", "error": str(exc), "generation": resident.generation}
        candidates = []
        for path, row in addresses:
            record, owner = bundle.scopes[path].rows[row]
            reference = bundle.entities.by_address[(path, row)]
            candidate = {"reference": reference.token, "entity_kind": reference.kind,
                         "identity": reference.as_dict(), "record_path": path,
                         "record_key": owner.key,
                         "stability": "generation" if reference.generation is not None else "native"}
            if getattr(record, "name", None):
                candidate["canonical_name"] = record.name
            candidates.append(candidate)
        status = "verified" if len(candidates) == 1 else "ambiguous" if candidates else "not_found"
        result = {"status": status, "generation": resident.generation, "candidates": candidates}
        if len(candidates) == 1:
            result.update(candidates[0])
        return result

    async def resolve_host_identity(self, selector: str) -> dict[str, Any]:
        """Resolve source locators from the current resident generation only."""
        if not self.ready:
            return {"status": "unavailable", "error": "topology2_unavailable"}
        resident = self.capture()
        assets = self.resolve_reference(selector)
        if len(assets) != 1:
            # Logical monitoring objects may be queried through Checkmk, but
            # must never be treated as connectable physical inventory hosts.
            targets = [target for name, target in resident.snapshot.monitoring_targets.items()
                       if name.casefold() == selector.strip().casefold()]
            if not assets and len(targets) == 1:
                target = targets[0]
                return {"status": "verified", "canonical_name": target.name,
                        "locators": {"checkmk_host": target.name},
                        "generation": resident.generation}
            return {"status": "ambiguous" if assets else "not_found",
                    "error": "host_identity_ambiguous" if assets else "host_identity_not_found",
                    "asset_ids": assets}
        host = resident.snapshot.hosts[assets[0]]
        connection = resident.snapshot.connection_targets.get(host.asset, {})
        locators = {"inventory_host": connection.get("inventory_host", host.name),
                    "address": connection.get("address") or host.checkmk_address or host.reported_checkmk_address or ""}
        if resident.inventory_path:
            locators["inventory_path"] = resident.inventory_path
        if connection.get("monitored", True):
            locators["checkmk_host"] = host.name
        addresses = (resident.snapshot.ips_by_asset.get(host.asset, ()) if resident.snapshot.indexes is not None else
                     (ip for ip, members in resident.snapshot.by_ip.items() if host.asset in members))
        from .identity import host_identity_evidence
        return {"status": "verified", "canonical_name": host.name,
                "platform_family": host.platform, "asset_id": host.asset,
                "identity": {"aliases": list(host.aliases),
                             **host_identity_evidence(host),
                             "ipv4": sorted(ip for ip in addresses if ":" not in ip)},
                "locators": locators,
                "generation": resident.generation}

    async def resolve_history_reference(self, reference: dict[str, Any]) -> dict[str, Any]:
        """Re-resolve historical identity against the current graph, without replaying observations."""
        if not self.ready:
            return {"status": "unavailable", "error": "topology2_unavailable"}
        resident = self.capture()
        locators = reference.get("locators", {})
        entity_kind = reference.get("entity_kind", "host")
        exact = reference.get("entity_reference")
        if exact is not None:
            from .identity import EntityReference
            try:
                identity = EntityReference.from_dict(exact)
            except ValueError:
                return {"status": "invalid", "error": "invalid_historical_entity_reference",
                        "generation": resident.generation}
            organization = getattr(resident.snapshot, "organization", None)
            recorded_owner = dict(identity.scope).get("organization_id")
            if recorded_owner is not None and recorded_owner != getattr(organization, "id", None):
                return {"status": "invalid", "error": "historical_organization_mismatch",
                        "generation": resident.generation}
            expected_kind = {"host": "Host", "monitoring_target": "MonitoringTarget"}.get(entity_kind, entity_kind)
            if identity.kind != expected_kind or (identity.generation is not None
                    and identity.generation != reference.get("graph_generation")):
                return {"status": "invalid", "error": "historical_entity_reference_context_mismatch",
                        "generation": resident.generation}
            if identity.generation is None or identity.generation == resident.generation:
                result = await self.resolve_entity_identity(identity, kind=identity.kind, resident=resident)
                result["historical"] = True
                return result
            if identity.kind != "Host":
                return {"status": "unverified", "error": "historical_identity_requires_confirmation",
                        "generation": resident.generation, "historical": True}
        if entity_kind in {"monitoring_target", "MonitoringTarget"}:
            if reference.get("graph_generation") != resident.generation:
                return {"status": "unverified", "error": "historical_identity_requires_confirmation",
                        "generation": resident.generation}
            name = locators.get("name", reference.get("reference", ""))
            targets = [t for t in resident.snapshot.monitoring_targets.values()
                       if t.name.casefold() == str(name).casefold()]
            if len(targets) == 1:
                return {"status": "verified", "canonical_name": targets[0].name,
                        "generation": resident.generation, "historical": True}
            return {"status": "not_found", "generation": resident.generation}
        if entity_kind not in {"host", "Host"}:
            return {"status": "unverified", "error": "historical_identity_requires_confirmation",
                    "generation": resident.generation}
        # Strong hardware identities survive a graph rebuild or a rename. A name
        # alone must not silently bind an old physical host to replacement hardware.
        strong = [str(locators[key]) for key in ("product_uuid", "serial") if locators.get(key)]
        candidates = None
        for value in strong:
            matches = set(self.resolve_reference(value))
            candidates = matches if candidates is None else candidates & matches
        if not strong:
            if reference.get("graph_generation") != resident.generation:
                return {"status": "unverified", "error": "historical_identity_requires_confirmation",
                        "generation": resident.generation}
            asset = reference.get("asset_id")
            candidates = {asset} if asset in resident.snapshot.hosts else set()
        if len(candidates or ()) != 1:
            return {"status": "ambiguous" if candidates else "not_found",
                    "generation": resident.generation}
        result = await self.resolve_host_identity(next(iter(candidates)))
        result["historical"] = True
        return result

    async def is_known_host_reference(self, selector: str) -> bool:
        return self.ready and len(self.resolve_reference(selector)) == 1

    def semantic_view(self):
        """Return the semantic projection pinned to the current resident generation."""
        indexes = self.snapshot.indexes
        if indexes is None or indexes.semantic is None:
            raise Topology2Unavailable("topology2 semantic indexes are unavailable")
        return indexes.semantic.view

    def nfs_clients(self, authority: str) -> tuple[str, ...]:
        """Resolve one exact NFS authority; prefix similarities never imply aliases."""
        from .semantic import parse_nfs_source
        indexes = self.snapshot.indexes
        if indexes is None or indexes.semantic is None:
            return ()
        normalized, _, _ = parse_nfs_source(authority)
        return indexes.semantic.nfs_clients_by_authority.get(normalized, ())

    def nfs_exporters(self, path: str) -> tuple[str, ...]:
        """Return service-backed NFS exporters for one exact export path."""
        indexes = self.snapshot.indexes
        if indexes is None or indexes.semantic is None:
            return ()
        return indexes.semantic.nfs_exporters_by_path.get(path, ())

    def descendants(self, parent: str) -> tuple[str, ...]:
        """Return the complete Checkmk parent-tree closure for one canonical name."""
        indexes = self.snapshot.indexes
        if indexes is None or indexes.semantic is None:
            return ()
        key = indexes.semantic.aliases.get(parent.strip().casefold(), parent)
        return indexes.semantic.descendants_by_parent.get(key, ())

    def placements(self, guest: str) -> tuple[str, ...]:
        """Return explicit or evidence-backed hypervisor candidates for a guest."""
        indexes = self.snapshot.indexes
        if indexes is None or indexes.semantic is None:
            return ()
        key = indexes.semantic.aliases.get(guest.strip().casefold(), guest)
        return indexes.semantic.placements_by_guest.get(key, ())

    def semantic_host(self, reference: str):
        """Resolve one exact canonical name or alias to its semantic host profile."""
        indexes = self.snapshot.indexes
        if indexes is None or indexes.semantic is None:
            return None
        canonical = indexes.semantic.aliases.get(reference.strip().casefold())
        return indexes.semantic.view.hosts.get(canonical) if canonical else None

    def links(self, host: str) -> tuple:
        """Return unique LLDP observations incident to one canonical host."""
        indexes = self.snapshot.indexes
        if indexes is None or indexes.semantic is None:
            return ()
        canonical = indexes.semantic.aliases.get(host.strip().casefold(), host)
        keys = indexes.semantic.links_by_host.get(canonical, ())
        return tuple(indexes.semantic.view.links[key] for key in keys)

    def subnet(self, host: str):
        """Return the most-specific subnet attachment for a host's Checkmk address."""
        indexes = self.snapshot.indexes
        if indexes is None or indexes.semantic is None:
            return None
        key = indexes.semantic.aliases.get(host.strip().casefold(), host)
        return indexes.semantic.view.subnets.get(key)

    async def find_host_references(self, text: str) -> dict[str, Any]:
        """Provide exact source spans to NLP without another identity repository."""
        if not self.ready:
            return {"status": "unavailable", "references": [], "authoritative_host_count": 0}
        snapshot = self.snapshot
        if snapshot.indexes is not None:
            patterns = snapshot.indexes.reference_patterns
        else:
            names = set(snapshot.hosts)
            names.update(host.name for host in snapshot.hosts.values())
            names.update(alias for host in snapshot.hosts.values() for alias in host.aliases)
            for index in (snapshot.by_name, snapshot.by_ip, snapshot.by_mac, snapshot.by_serial):
                names.update(index)
            patterns = tuple(
                (name, re.compile(r"(?<![\w.:-])" + re.escape(name) + r"(?!\w|[.:-]\w)", re.IGNORECASE))
                for name in sorted(names, key=len, reverse=True) if name)
        references, occupied = [], set()
        for name, pattern in patterns:
            for match in pattern.finditer(text):
                positions = set(range(match.start(), match.end()))
                if positions & occupied:
                    continue
                assets = self.resolve_reference(match.group())
                if not assets:
                    continue
                occupied.update(positions)
                references.append({"status": "unique" if len(assets) == 1 else "ambiguous",
                    "start": match.start(), "end": match.end(), "text": match.group(),
                    "normalized_reference": name, "reference_type": "name", "asset_ids": assets,
                    "canonical_names": [snapshot.hosts[asset].name for asset in assets]})
        return {"status": "matched" if references else "not_found", "references": sorted(references, key=lambda r: r["start"]),
                "generation": self.capture().generation, "authoritative_host_count": len(snapshot.hosts)}

    async def _publish(self) -> ResidentGraph:
        """Collect, build off the event loop, validate, and atomically publish one graph."""
        started = perf_counter()
        previous = self._resident
        enrichment = None
        logger.info(
            "TOPOLOGY2 resident collection started previous_generation=%s",
            previous.generation if previous else "none",
        )
        try:
            previous_snapshot = previous.snapshot if previous else None
            # Disabling Checkmk suppresses every static Livestatus source read.
            # Remote collectors can still discover candidates from the inventory.
            raw = (await self.enricher.collect_static(self.reader) if self.enricher is not None
                   else await collect(self.reader) if self.check_mk_enabled else RawData(required_queries=()))
            failed = [name for name in raw.required_queries if name in raw.failures]
            if failed:
                raise Topology2Unavailable(f"required topology2 sources failed: {', '.join(failed)}")
            generation = f"topology2-{uuid4().hex}"
            enrichment = await self.enricher.acquire(raw, previous_snapshot,
                generation=generation) if self.enricher is not None else None
            if enrichment is not None:
                failed_inventory = [key for key in ("inventory:baseline", "inventory:runtime")
                                    if key in enrichment.failures]
                if failed_inventory:
                    raise Topology2Unavailable("connection inventory preparation failed: " + ", ".join(failed_inventory))
            snapshot = await asyncio.to_thread(build, raw, catalogue=self.reader.catalogue,
                                               enrichment=enrichment, rebuild_indexes=False)
            snapshot.network_domain_id = self.network_domain_id
            if self.organization is not None:
                from .records import Organization, from_mapping
                owner, settings = self.organization
                snapshot.organization = from_mapping(Organization, {
                    "id": owner, "name": settings.name, **settings.attributes.model_dump(exclude_none=True),
                    "network_domains": {key: {"id": key, **value.model_dump()} for key, value in settings.network_domains.items()},
                    "sources": {"configuration": {"metadata": {"state": "configured", "adapter": "sources/config.yml"}}},
                })
            if self.enricher is not None:
                await self.enricher.collect_domains(snapshot, previous_snapshot)
            if self.network_discovery is not None:
                from .records import Subnet
                for network in getattr(getattr(self.network_discovery, "settings", None), "networks", ()):
                    snapshot.subnets[network.id] = Subnet(cidr=network.cidr, declaration="configured",
                        network_id=network.id, name=network.name,
                        network_domain_id=getattr(network, "network_domain_id", None),
                        dns_domains=getattr(network, "dns_domains", []),
                        dns_servers=network.dns_servers if network.dns_servers is not None else self.network_discovery.settings.nmap_dns_servers)
                from .discovery_enrichment import enrich_cached
                await enrich_cached(snapshot, self.network_discovery, self.reader.catalogue.declaration,
                                    monitored_names=set(raw.hosts), resolver=self.dns_resolver, rebuild_indexes=False)
            if self.dns_resolver is not None:
                from .dns_enrichment import enrich
                await enrich(snapshot, self.dns_resolver, self.reader.catalogue.declaration, rebuild_indexes=False)
            await asyncio.to_thread(reindex, snapshot, self.reader.catalogue.declaration, generation=generation)
            from nerdush.discovery.acquisition_errors import safe_detail
            for source, reason in sorted(snapshot.source_failures.items()):
                logger.warning("TOPOLOGY2 resident source incomplete source=%s reason=%s", source, safe_detail(reason))
            has_entities = snapshot.indexes is not None and snapshot.indexes.entities is not None and bool(snapshot.indexes.entities.by_address)
            if not snapshot.hosts and not snapshot.monitoring_targets and not has_entities:
                raise Topology2Unavailable("topology2 collection returned no infrastructure objects")
            if enrichment is not None:
                await self.enricher.publish_inventory(enrichment, generation)
            collected_at = datetime.now(UTC).isoformat()
            inventory_path = enrichment.plan.inventory_path if enrichment is not None and enrichment.plan is not None else None
            if enrichment is not None and enrichment.plan is not None and not inventory_path:
                raise Topology2Unavailable("validated staged connection inventory is unavailable")
            resident = ResidentGraph(snapshot, generation, collected_at, inventory_path)
            if inventory_path:
                from .connection_inventory import promote_staged
                # No await separates the short public-file commit and reference
                # swap. Existing callers keep their immutable generation file.
                promote_staged(inventory_path, self.enricher.settings)
                self._inventory_paths.add(inventory_path)
            self._resident = resident
            logger.info(
                "TOPOLOGY2 resident ready generation=%s collected_at=%s hosts=%s monitoring_targets=%s "
                "services=%s source_failures=%s component_unmatched=%s elapsed_s=%.3f",
                resident.generation, resident.collected_at, len(snapshot.hosts), len(snapshot.monitoring_targets),
                sum(len(h.services) for h in snapshot.hosts.values())
                + sum(len(h.checks) for h in snapshot.monitoring_targets.values()),
                len(snapshot.source_failures), len(snapshot.component_report.gaps), perf_counter() - started,
            )
            return resident
        except BaseException:
            if self.enricher is not None:
                try:
                    await self.enricher.rollback_inventory(enrichment)
                except Exception:
                    logger.exception("TOPOLOGY2 inventory rollback failed")
            logger.exception(
                "TOPOLOGY2 resident collection failed retained_generation=%s elapsed_s=%.3f",
                previous.generation if previous else "none", perf_counter() - started,
            )
            raise
        finally:
            # The resident objects are the retained data. Do not also retain the
            # large raw inventory response in the collection-pass reader cache.
            self.reader.forget()

    async def request(self, consumer: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run a compatibility consumer against the pinned Python graph."""
        snapshot = self.capture().snapshot
        return await snapshot.request(self.reader, consumer, *args, **kwargs)

    def close(self) -> None:
        """Remove private generations after application callers have stopped."""
        from .connection_inventory import discard_staged
        for path in self._inventory_paths:
            discard_staged(path)
        self._inventory_paths.clear()


def build_repository(settings: CheckmkSettings, query_limits: Topology2QuerySettings | None = None,
                     *, live_enabled: bool = True, topology_settings=None, ipv6: bool = False) -> Topology2Repository:
    """Load declarations once and reuse the existing socket, timeout and concurrency settings."""
    catalogue = load_catalogue(Path(__file__).resolve().parents[2] / "YAML/queries.yml")
    from .catalogue import compile_catalogue
    declaration = copy(catalogue.declaration)
    declaration.ipv6_enabled = ipv6
    catalogue = compile_catalogue(catalogue.document, declaration)
    enricher = None
    if topology_settings is not None and topology_settings.enrichment is not None:
        zone = topology_settings.enrichment.checkmk_inventory_timezone
        if zone is not None:
            # Keep the cached shared catalogue untouched. Calendar timestamps
            # were encoded in the inventory site timezone, not necessarily UTC.
            from copy import deepcopy
            from .catalogue import compile_catalogue
            declaration = copy(catalogue.declaration)
            declaration.normalization = deepcopy(catalogue.declaration.normalization)
            for step in declaration.normalization["profiles"]["checkmk.bios"]["fields"]["date"]["steps"]:
                if step["op"] == "iso_date":
                    step["timezone"] = zone
            catalogue = compile_catalogue(catalogue.document, declaration)
    check_mk_enabled = topology_settings.collectors.check_mk if topology_settings is not None else True
    if topology_settings is not None and topology_settings.enrichment is not None:
        from .enrichment import GraphEnricher
        enricher = GraphEnricher(topology_settings, catalogue.declaration)
        check_mk_enabled = any(True for _ in enricher.registry.phase("static", topology_settings))
    elif topology_settings is not None and topology_settings.remote_collectors_enabled:
        raise ValueError("remote topology collectors require topology.enrichment settings")
    repository = Topology2Repository(build_reader(
        settings.livestatus_socket, catalogue, timeout_seconds=settings.query_timeout_seconds,
        max_concurrent=settings.max_concurrent_queries,
    ), query_limits, live_enabled=live_enabled, check_mk_enabled=check_mk_enabled, enricher=enricher)
    repository.network_domain_id = getattr(topology_settings, "network_domain_id", None)
    return repository



