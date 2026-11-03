# Network probe orchestration for explicitly configured discovery scopes.

from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import json
import logging
import time
import xml.etree.ElementTree as ET
from typing import Any, Literal

from nerdush.config import NetworkDiscoveryNetworkSettings, NetworkDiscoverySettings

logger = logging.getLogger(__name__)


class NetworkDiscoveryService:
    """Fping-filtered fast nmap discovery backed by per-host Redis TTL caches.

    Fping selects reachable IPv4 targets. Fast nmap records reverse DNS and
    common open TCP ports; no deep, UDP, OS or NSE probes are launched.
    """

    FPING_CACHE_PREFIX = "nerdush:network-discovery:fping:v1"
    CACHE_PREFIX = FPING_CACHE_PREFIX  # backward-compatible alias from v0.7.8
    NMAP_CACHE_PREFIX = "nerdush:network-discovery:nmap:v3"
    NMAP_PROFILE_VERSION = 3
    NMAP_PROFILE = "fast-v3"

    # Initialize NetworkDiscoveryService from the supplied settings and collaborators.
    def __init__(self, redis_client: Any, settings: NetworkDiscoverySettings, *, organization_id: str | None = None) -> None:
        from nerdush.organization import cache_key
        domain = (json.dumps(sorted((item.id, item.network_domain_id) for item in settings.networks))
                  if any(item.network_domain_id for item in settings.networks) else None)
        self.FPING_CACHE_PREFIX = cache_key(type(self).FPING_CACHE_PREFIX, owner=organization_id, domain=domain)
        self.NMAP_CACHE_PREFIX = cache_key(type(self).NMAP_CACHE_PREFIX, owner=organization_id, domain=domain)
        self.CACHE_PREFIX = self.FPING_CACHE_PREFIX
        self.redis = redis_client
        self.settings = settings
        self.networks = {item.id: item for item in settings.networks}
        self._fping_locks: dict[str, asyncio.Lock] = {
            network_id: asyncio.Lock() for network_id in self.networks
        }
        self._nmap_locks: dict[str, asyncio.Lock] = {
            network_id: asyncio.Lock() for network_id in self.networks
        }

    # Produce configured networks for network discovery.
    def configured_networks(self) -> list[dict[str, Any]]:
        return [
            {
                "id": item.id,
                "cidr": item.cidr,
                "name": item.name,
                "role_hint": item.role_hint,
                "dns_servers": self._effective_nmap_dns_servers(item),
            }
            for item in self.settings.networks
        ]

    # Select networks.
    def _select_networks(self, network_id: str = "") -> list[NetworkDiscoveryNetworkSettings]:
        if not self.settings.enabled:
            raise RuntimeError("network discovery is disabled")
        if not self.networks:
            raise RuntimeError(
                "network discovery has no configured networks; add network_discovery.networks"
            )

        requested = str(network_id or "").strip()
        if requested and requested.lower() != "all":
            if requested not in self.networks:
                allowed = ", ".join(sorted(self.networks))
                raise ValueError(
                    f"unknown network_id {requested!r}; configured networks: {allowed}"
                )
            return [self.networks[requested]]
        return list(self.settings.networks)

    # Produce effective nmap dns servers for network discovery.
    def _effective_nmap_dns_servers(
        self, network: NetworkDiscoveryNetworkSettings
    ) -> list[str]:
        if network.dns_servers is not None:
            return list(network.dns_servers)
        return list(self.settings.nmap_dns_servers)

    # ------------------------------------------------------------------
    # Stage 1: fping reachability discovery
    # ------------------------------------------------------------------
    # Discover the requested value.
    async def discover(
        self,
        network_id: str = "",
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        selected = self._select_networks(network_id)
        results = []
        for network in selected:
            results.append(
                await self._discover_fping_network(network, force_refresh=force_refresh)
            )

        all_hosts = sorted(
            {host for result in results for host in result["hosts"]},
            key=lambda value: int(ipaddress.ip_address(value)),
        )
        return {
            "source": "fping",
            "force_refresh": bool(force_refresh),
            "cache_ttl_seconds": self.settings.cache_ttl_seconds,
            "fping_timeout_ms": self.settings.timeout_ms,
            "network_count": len(results),
            "host_count": len(all_hosts),
            "hosts": all_hosts,
            "networks": results,
        }

    # Discover fping network.
    async def _discover_fping_network(
        self,
        network: NetworkDiscoveryNetworkSettings,
        *,
        force_refresh: bool,
    ) -> dict[str, Any]:
        lock = self._fping_locks[network.id]
        async with lock:
            if not force_refresh:
                cached = await self._load_fping_cache(network)
                if cached is not None:
                    logger.info(
                        "Network discovery fping cache hit network_id=%s hosts=%d ttl_seconds=%d",
                        network.id,
                        len(cached["hosts"]),
                        cached["cache_ttl_remaining_seconds"],
                    )
                    return cached
            logger.info(
                "Network discovery fping scan start network_id=%s cidr=%s forced=%s",
                network.id,
                network.cidr,
                force_refresh,
            )
            return await self._scan_and_cache_fping(network, forced=force_refresh)

    # Build the fping cache key from network_id.
    def _fping_cache_key(self, network_id: str) -> str:
        return f"{self.FPING_CACHE_PREFIX}:{network_id}"

    # Load fping cache.
    async def _load_fping_cache(
        self, network: NetworkDiscoveryNetworkSettings
    ) -> dict[str, Any] | None:
        key = self._fping_cache_key(network.id)
        raw = await self.redis.get(key)
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            await self.redis.delete(key)
            return None
        if not isinstance(value, dict) or not isinstance(value.get("hosts"), list):
            await self.redis.delete(key)
            return None
        try:
            compatible = (
                value.get("network_id") == network.id
                and value.get("cidr") == network.cidr
                and int(value.get("fping_timeout_ms", -1)) == self.settings.timeout_ms
                and int(value.get("cache_ttl_seconds", -1))
                == self.settings.cache_ttl_seconds
            )
        except (TypeError, ValueError):
            compatible = False
        if not compatible:
            await self.redis.delete(key)
            return None

        try:
            hosts = self._normalize_target_hosts(network, value["hosts"])
            expires_at = dt.datetime.fromisoformat(str(value["expires_at"]))
            if expires_at.tzinfo is None:
                raise ValueError("expires_at must include a timezone")
        except (KeyError, TypeError, ValueError):
            await self.redis.delete(key)
            return None
        now = dt.datetime.now(dt.timezone.utc)
        payload_ttl = int((expires_at.astimezone(dt.timezone.utc) - now).total_seconds())
        if payload_ttl <= 0:
            await self.redis.delete(key)
            return None

        ttl = await self.redis.ttl(key)
        if ttl is None or int(ttl) <= 0:
            await self.redis.delete(key)
            return None

        result = dict(value)
        result["hosts"] = hosts
        result["host_count"] = len(hosts)
        result["cache_hit"] = True
        # Redis expiry and the persisted evidence timestamp are both freshness
        # boundaries. Use the earlier one and rescan if either has expired.
        result["cache_ttl_remaining_seconds"] = min(int(ttl), payload_ttl)
        result["forced"] = False
        return result

    # Scan and cache fping.
    async def _scan_and_cache_fping(
        self,
        network: NetworkDiscoveryNetworkSettings,
        *,
        forced: bool,
    ) -> dict[str, Any]:
        started = time.monotonic()
        hosts = await self._run_fping(network.cidr)
        duration_ms = round((time.monotonic() - started) * 1000)
        now = dt.datetime.now(dt.timezone.utc)
        expires = now + dt.timedelta(seconds=self.settings.cache_ttl_seconds)
        value = {
            "network_id": network.id,
            "cidr": network.cidr,
            "name": network.name,
            "role_hint": network.role_hint,
            "hosts": hosts,
            "host_count": len(hosts),
            "scanned_at": now.isoformat(),
            "expires_at": expires.isoformat(),
            "scan_duration_ms": duration_ms,
            "fping_timeout_ms": self.settings.timeout_ms,
            "cache_ttl_seconds": self.settings.cache_ttl_seconds,
        }
        await self.redis.set(
            self._fping_cache_key(network.id),
            json.dumps(value, ensure_ascii=False, separators=(",", ":")),
            ex=self.settings.cache_ttl_seconds,
        )
        result = dict(value)
        result["cache_hit"] = False
        result["cache_ttl_remaining_seconds"] = self.settings.cache_ttl_seconds
        result["forced"] = bool(forced)
        logger.info(
            "Network discovery fping scan complete network_id=%s hosts=%d duration_ms=%d ttl_seconds=%d",
            network.id,
            len(hosts),
            duration_ms,
            self.settings.cache_ttl_seconds,
        )
        return result

    # Run fping.
    async def _run_fping(self, cidr: str) -> list[str]:
        args = [
            self.settings.fping_binary,
            "-4",
            "-a",
            "-A",
            "-r",
            "0",
            "-t",
            str(self.settings.timeout_ms),
            "-g",
            cidr,
        ]
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"fping executable was not found: {self.settings.fping_binary}"
            ) from exc

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=self.settings.process_timeout_seconds
            )
        except asyncio.TimeoutError as exc:
            process.kill()
            await process.communicate()
            raise RuntimeError(
                "fping scan exceeded process timeout of "
                f"{self.settings.process_timeout_seconds}s for {cidr}"
            ) from exc

        if process.returncode not in (0, 1):
            detail = stderr.decode("utf-8", errors="replace").strip()[-2000:]
            raise RuntimeError(
                f"fping failed for {cidr} with exit code {process.returncode}: {detail}"
            )

        network = ipaddress.ip_network(cidr, strict=False)
        hosts: set[str] = set()
        for line in stdout.decode("utf-8", errors="replace").splitlines():
            candidate = line.strip().split()[0] if line.strip() else ""
            try:
                address = ipaddress.ip_address(candidate)
            except ValueError:
                continue
            if address.version == 4 and address in network:
                hosts.add(str(address))
        return sorted(hosts, key=lambda value: int(ipaddress.ip_address(value)))

    # ------------------------------------------------------------------
    # Stage 2: nmap enrichment
    # ------------------------------------------------------------------
    # Discover nmap.
    # Probe scope and timeouts come from discovery settings; the parsed result is kept
    # separate from raw probe output.
    async def discover_nmap(
        self,
        network_id: str = "",
        *,
        stage: Literal["fast"] = "fast",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        if not self.settings.nmap_enabled:
            raise RuntimeError("nmap discovery is disabled")
        if stage != "fast":
            raise ValueError(f"unsupported nmap discovery stage: {stage}; only fast is supported")
        results = [await self._discover_nmap_network(network, force_refresh=force_refresh)
                   for network in self._select_networks(network_id)]

        all_rows = [row for result in results for row in result["hosts"]]
        return {
            "source": "nmap",
            "profile": self.NMAP_PROFILE,
            "profile_version": self.NMAP_PROFILE_VERSION,
            "stage": stage,
            "force_refresh": bool(force_refresh),
            "fast_cache_ttl_seconds": self.settings.nmap_fast_cache_ttl_seconds,
            "network_count": len(results),
            "host_count": len(all_rows),
            "hosts": all_rows,
            "networks": results,
        }

    async def get_cached_nmap(self, network_id: str = "") -> dict[str, Any]:
        """Return per-host nmap records. Never invokes fping or nmap."""
        selected = self._select_networks(network_id)
        results = []
        for network in selected:
            fping = await self._load_fping_cache(network)
            if fping is None:
                results.append(self._missing_nmap_network(network))
                continue
            hosts = list(fping.get("hosts", []))
            fast = await self._load_nmap_host_records(network, hosts)
            result = self._assemble_nmap_network(
                network,
                hosts=hosts,
                fast=fast,
                fast_scanned=set(),
                forced=False,
            )
            result["cache_missing"] = not fast
            results.append(result)
        return {
            "source": "nmap",
            "cached_only": True,
            "profile": self.NMAP_PROFILE,
            "profile_version": self.NMAP_PROFILE_VERSION,
            "fast_cache_ttl_seconds": self.settings.nmap_fast_cache_ttl_seconds,
            "network_count": len(results),
            "host_count": sum(item["host_count"] for item in results),
            "networks": results,
        }

    async def get_cached_fping(self, network_id: str = "") -> dict[str, Any]:
        """Return only cached fping tables. Never invokes fping."""
        selected = self._select_networks(network_id)
        results = []
        for network in selected:
            cached = await self._load_fping_cache(network)
            results.append(
                cached
                if cached is not None
                else {
                    "network_id": network.id,
                    "cidr": network.cidr,
                    "name": network.name,
                    "role_hint": network.role_hint,
                    "hosts": [],
                    "host_count": 0,
                    "cache_hit": False,
                    "cache_missing": True,
                    "cache_ttl_remaining_seconds": 0,
                }
            )
        return {
            "source": "fping",
            "cached_only": True,
            "network_count": len(results),
            "host_count": sum(item["host_count"] for item in results),
            "networks": results,
        }

    async def cached_observations(self) -> list[dict[str, Any]]:
        """Expose original host/stage evidence without scans or timestamp refresh."""
        # fping filters acquisition, not the lifetime of independently cached
        # nmap evidence; reachability may expire while a fast scan is running.
        networks = {network.id: network for network in self._select_networks("all")}
        hosts = {network_id: set() for network_id in networks}
        prefix = self.NMAP_CACHE_PREFIX + ":"
        async for key in self.redis.scan_iter(match=prefix + "*:fast:*", count=256):
            key = key.decode() if isinstance(key, bytes) else key
            parts = key.removeprefix(prefix).split(":", 2)
            if len(parts) != 3 or parts[0] not in networks or parts[1] != "fast":
                continue
            try:
                hosts[parts[0]].update(self._normalize_target_hosts(networks[parts[0]], [parts[2]]))
            except ValueError:
                continue
        entries = []
        for network_id, network in networks.items():
            fast = await self._load_nmap_host_records(network, sorted(hosts[network_id]))
            now = dt.datetime.now(dt.timezone.utc)
            entries.extend(entry for entry in fast.values()
                           if dt.datetime.fromisoformat(entry["expires_at"]) > now)
        return entries

    # Build the nmap host cache key from network_id and stage.
    def _nmap_host_cache_key(self, network_id: str, stage: str, ip: str) -> str:
        return f"{self.NMAP_CACHE_PREFIX}:{network_id}:{stage}:{ip}"

    # Produce missing nmap network for network discovery.
    def _missing_nmap_network(
        self, network: NetworkDiscoveryNetworkSettings
    ) -> dict[str, Any]:
        return {
            "network_id": network.id,
            "cidr": network.cidr,
            "name": network.name,
            "role_hint": network.role_hint,
            "hosts": [],
            "host_count": 0,
            "cache_hit": False,
            "cache_missing": True,
            "fast_cached_host_count": 0,
            "fast_scanned_host_count": 0,
        }

    # Discover nmap network.
    # Probe scope and timeouts come from discovery settings; the parsed result is kept
    # separate from raw probe output.
    async def _discover_nmap_network(
        self, network: NetworkDiscoveryNetworkSettings, *, force_refresh: bool,
    ) -> dict[str, Any]:
        async with self._nmap_locks[network.id]:
            fping = await self._discover_fping_network(network, force_refresh=False)
            hosts = list(fping["hosts"])
            fast = await self._load_nmap_host_records(network, hosts)
            targets = hosts if force_refresh else [ip for ip in hosts if ip not in fast]
            scanned, errors = await self._scan_nmap_stage(network, stage="fast", hosts=targets)
            fast.update(scanned)
            result = self._assemble_nmap_network(network, hosts=hosts, fast=fast,
                                                 fast_scanned=set(scanned), forced=force_refresh)
            result.update(target_hosts=list(hosts),
                          target_source="validated_fping_cache" if fping.get("cache_hit") else "fping_refresh",
                          fping_refreshed=not bool(fping.get("cache_hit")),
                          fping_cache_ttl_remaining_seconds=fping.get("cache_ttl_remaining_seconds", 0),
                          scan_errors=errors, scan_error_count=len(errors))
            logger.info("Network discovery fast complete network_id=%s targets=%d scanned=%d errors=%d",
                        network.id, len(hosts), len(scanned), len(errors))
            return result

    # Normalize target hosts.
    @staticmethod
    def _normalize_target_hosts(
        network: NetworkDiscoveryNetworkSettings, hosts: list[Any]
    ) -> list[str]:
        if not isinstance(hosts, list):
            raise TypeError("target hosts must be a list")
        allowed = ipaddress.ip_network(network.cidr, strict=False)
        normalized: set[str] = set()
        for candidate in hosts:
            try:
                address = ipaddress.ip_address(str(candidate))
            except ValueError as exc:
                raise ValueError(
                    f"invalid target host {candidate!r} for network {network.id}"
                ) from exc
            if address.version != 4 or address not in allowed:
                raise ValueError(
                    f"target host {address} is outside configured network {network.id}"
                )
            normalized.add(str(address))
        return sorted(normalized, key=lambda value: int(ipaddress.ip_address(value)))

    # Load nmap host cache.
    # Probe scope and timeouts come from discovery settings; the parsed result is kept
    # separate from raw probe output.
    async def _load_nmap_host_cache(
        self,
        network: NetworkDiscoveryNetworkSettings,
        *,
        stage: str,
        ip: str,
    ) -> dict[str, Any] | None:
        if stage != "fast":
            return None
        key = self._nmap_host_cache_key(network.id, stage, ip)
        raw = await self.redis.get(key)
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            await self.redis.delete(key)
            return None
        if not isinstance(value, dict) or not isinstance(value.get("row"), dict):
            await self.redis.delete(key)
            return None
        dns_servers = (
            self._effective_nmap_dns_servers(network)
            if self.settings.nmap_reverse_dns
            else []
        )
        expected_ttl = self._nmap_stage_ttl(stage)
        if (
            value.get("network_id") != network.id
            or value.get("cidr") != network.cidr
            or value.get("ip") != ip
            or value.get("stage") != stage
            or int(value.get("profile_version", -1)) != self.NMAP_PROFILE_VERSION
            or int(value.get("cache_ttl_seconds", -1))
            != expected_ttl
            or bool(value.get("reverse_dns", False)) != self.settings.nmap_reverse_dns
            or list(value.get("dns_servers", []))
            != dns_servers
            or (
                stage == "fast"
                and int(value.get("fast_top_ports", -1))
                != self.settings.nmap_fast_top_ports
            )
        ):
            await self.redis.delete(key)
            return None

        ttl = await self.redis.ttl(key)
        if ttl is None or int(ttl) < 0:
            await self.redis.delete(key)
            return None

        value["cache_ttl_remaining_seconds"] = int(ttl)
        return value

    # Load nmap host records.
    async def _load_nmap_host_records(
        self, network: NetworkDiscoveryNetworkSettings, hosts: list[str],
    ) -> dict[str, dict[str, Any]]:
        records = {}
        size = self.settings.nmap_scan_batch_size
        for offset in range(0, len(hosts), size):
            batch = hosts[offset:offset + size]
            values = await asyncio.gather(*(self._load_nmap_host_cache(network, stage="fast", ip=ip)
                                            for ip in batch))
            records.update((ip, value) for ip, value in zip(batch, values) if value is not None)
        return records

    # Run one bounded Nmap stage over the configured target set.
    # Valid per-host observations avoid repeated network work.
    async def _scan_nmap_stage(
        self,
        network: NetworkDiscoveryNetworkSettings,
        *,
        stage: str,
        hosts: list[str],
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        if stage != "fast":
            raise ValueError(f"unsupported nmap stage: {stage}")
        results: dict[str, dict[str, Any]] = {}
        errors: list[dict[str, Any]] = []
        dns_servers = (
            self._effective_nmap_dns_servers(network)
            if self.settings.nmap_reverse_dns
            else []
        )
        size = self.settings.nmap_scan_batch_size
        for offset in range(0, len(hosts), size):
            batch = hosts[offset : offset + size]
            batch_number = offset // size + 1
            started = time.monotonic()
            protocol = "fast"
            logger.info(
                "Network discovery nmap batch start network_id=%s stage=%s batch=%d hosts=%d",
                network.id,
                stage,
                batch_number,
                len(batch),
            )
            try:
                rows = await self._run_nmap(
                    batch, protocol=protocol, dns_servers=dns_servers
                )
            except Exception as exc:
                error = self._nmap_scan_error(
                    stage=stage,
                    protocol=protocol,
                    hosts=batch,
                    exc=exc,
                )
                errors.append(error)
                logger.exception(
                    "Network discovery nmap batch failed network_id=%s stage=%s "
                    "protocol=%s batch=%d hosts=%d",
                    network.id,
                    stage,
                    protocol,
                    batch_number,
                    len(batch),
                )
                continue

            duration_ms = round((time.monotonic() - started) * 1000)
            by_ip = {row["ip"]: row for row in rows}
            for ip in batch:
                try:
                    entry = await self._cache_nmap_host(
                        network,
                        stage=stage,
                        ip=ip,
                        row=by_ip.get(ip, self._empty_nmap_row(ip)),
                        scan_duration_ms=duration_ms,
                    )
                except Exception as exc:
                    errors.append(
                        self._nmap_scan_error(
                            stage=stage,
                            protocol="redis",
                            hosts=[ip],
                            exc=exc,
                        )
                    )
                    logger.exception(
                        "Network discovery nmap host cache write failed "
                        "network_id=%s stage=%s ip=%s",
                        network.id,
                        stage,
                        ip,
                    )
                    continue
                results[ip] = entry
            logger.info(
                "Network discovery nmap batch complete network_id=%s stage=%s "
                "batch=%d hosts=%d cached=%d duration_ms=%d",
                network.id,
                stage,
                batch_number,
                len(batch),
                sum(1 for ip in batch if ip in results),
                duration_ms,
            )
        return results, errors

    # Produce nmap scan error for network discovery.
    @staticmethod
    def _nmap_scan_error(
        *, stage: str, protocol: str, hosts: list[str], exc: Exception
    ) -> dict[str, Any]:
        message = " ".join(str(exc).split())[:1000]
        return {
            "stage": stage,
            "protocol": protocol,
            "hosts": list(hosts),
            "host_count": len(hosts),
            "error_type": type(exc).__name__,
            "message": message,
        }

    # Produce cache nmap host for network discovery.
    async def _cache_nmap_host(
        self,
        network: NetworkDiscoveryNetworkSettings,
        *,
        stage: str,
        ip: str,
        row: dict[str, Any],
        scan_duration_ms: int,
    ) -> dict[str, Any]:
        ttl = self._nmap_stage_ttl(stage)
        now = dt.datetime.now(dt.timezone.utc)
        expires = now + dt.timedelta(seconds=ttl)
        dns_servers = (
            self._effective_nmap_dns_servers(network)
            if self.settings.nmap_reverse_dns
            else []
        )
        value = {
            "network_id": network.id,
            "cidr": network.cidr,
            "ip": ip,
            "source": "nmap",
            "stage": stage,
            "profile": self.NMAP_PROFILE,
            "profile_version": self.NMAP_PROFILE_VERSION,
            "row": row,
            "scanned_at": now.isoformat(),
            "expires_at": expires.isoformat(),
            "scan_duration_ms": scan_duration_ms,
            "cache_ttl_seconds": ttl,
            "reverse_dns": self.settings.nmap_reverse_dns,
            "dns_servers": dns_servers,
            "fast_top_ports": self.settings.nmap_fast_top_ports,
        }
        # Redis SET with EX is atomic for this host/stage. Other hosts retain
        # their own independent TTL and are unaffected by this update.
        await self.redis.set(
            self._nmap_host_cache_key(network.id, stage, ip),
            json.dumps(value, ensure_ascii=False, separators=(",", ":")),
            ex=ttl,
        )
        value["cache_ttl_remaining_seconds"] = ttl
        return value

    # Produce assemble nmap network for network discovery.
    def _assemble_nmap_network(
        self,
        network: NetworkDiscoveryNetworkSettings,
        *,
        hosts: list[str],
        fast: dict[str, dict[str, Any]],
        fast_scanned: set[str],
        forced: bool,
    ) -> dict[str, Any]:
        rows = []
        for ip in hosts:
            fast_entry = fast.get(ip)
            row = dict(fast_entry["row"]) if fast_entry else self._empty_nmap_row(ip)
            row["scan_stages"] = {"fast": self._nmap_stage_status(fast_entry, ip in fast_scanned)}
            rows.append(row)
        return {
            "network_id": network.id,
            "cidr": network.cidr,
            "name": network.name,
            "role_hint": network.role_hint,
            "source": "nmap",
            "profile": self.NMAP_PROFILE,
            "profile_version": self.NMAP_PROFILE_VERSION,
            "reverse_dns": self.settings.nmap_reverse_dns,
            "dns_servers": (
                self._effective_nmap_dns_servers(network)
                if self.settings.nmap_reverse_dns
                else []
            ),
            "hosts": rows,
            "host_count": len(rows),
            "cache_hit": not fast_scanned,
            "forced": bool(forced),
            "fast_cached_host_count": len(fast) - len(fast_scanned),
            "fast_scanned_host_count": len(fast_scanned),
            "fast_cache_ttl_seconds": self.settings.nmap_fast_cache_ttl_seconds,
        }

    # Produce nmap stage status for network discovery.
    @staticmethod
    def _nmap_stage_status(
        entry: dict[str, Any] | None, scanned: bool
    ) -> dict[str, Any]:
        if entry is None:
            return {"available": False, "refreshed": False, "ttl_remaining_seconds": 0}
        return {
            "available": True,
            "refreshed": bool(scanned),
            "scanned_at": entry.get("scanned_at"),
            "expires_at": entry.get("expires_at"),
            "ttl_remaining_seconds": int(entry.get("cache_ttl_remaining_seconds", 0)),
        }

    # Produce nmap stage ttl for network discovery.
    def _nmap_stage_ttl(self, stage: str) -> int:
        if stage == "fast":
            return self.settings.nmap_fast_cache_ttl_seconds
        raise ValueError(f"unsupported nmap stage: {stage}")

    # Run nmap.
    # Probe scope and timeouts come from discovery settings; the parsed result is kept
    # separate from raw probe output.
    async def _run_nmap(
        self,
        hosts: list[str],
        *,
        protocol: str,
        dns_servers: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        if protocol != "fast":
            raise ValueError(f"unsupported nmap protocol: {protocol}")

        args = [self.settings.nmap_binary, "-Pn"]
        if self.settings.nmap_reverse_dns:
            args.append("-R")
            if dns_servers:
                args.extend(["--dns-servers", ",".join(dns_servers)])
        else:
            args.append("-n")
        args.extend(
            [
                "-sS",
                "--top-ports",
                str(self.settings.nmap_fast_top_ports),
                "--open",
                "--reason",
                "--max-retries",
                "1",
                "-T4",
            ]
        )
        args.extend(["-oX", "-", "-iL", "-"])

        target_input = ("\n".join(hosts) + "\n").encode("ascii")
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"nmap executable was not found: {self.settings.nmap_binary}"
            ) from exc

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(input=target_input),
                timeout=self.settings.nmap_process_timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            process.kill()
            await process.communicate()
            raise RuntimeError(
                f"nmap {protocol} scan exceeded process timeout of "
                f"{self.settings.nmap_process_timeout_seconds}s"
            ) from exc

        if process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()[-4000:]
            raise RuntimeError(
                f"nmap {protocol} scan failed with exit code {process.returncode}: {detail}"
            )

        try:
            root = ET.fromstring(stdout)
        except ET.ParseError as exc:
            raise RuntimeError(f"nmap returned invalid XML for {protocol} scan") from exc
        return self._parse_nmap_xml(root)

    # Produce empty nmap row for network discovery.
    @classmethod
    def _empty_nmap_row(cls, ip: str) -> dict[str, Any]:
        return {
            "ip": ip,
            "hostname": "",
            "mac": "",
            "mac_vendor": "",
            "os": None,
            "uptime": None,
            "distance": None,
            "ports": [],
            "host_scripts": {},
            "trace": [],
        }

    # Convert Nmap XML into the host and interface fields used by discovery.
    # Parsing remains separate from probing so malformed output can be reported
    # explicitly.
    @classmethod
    def _parse_nmap_xml(cls, root: ET.Element) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for host in root.findall("host"):
            status = host.find("status")
            if status is not None and status.get("state") not in (None, "up"):
                continue

            ipv4 = ""
            mac = ""
            mac_vendor = ""
            for address in host.findall("address"):
                addrtype = address.get("addrtype")
                if addrtype == "ipv4":
                    ipv4 = address.get("addr", "")
                elif addrtype == "mac":
                    mac = address.get("addr", "").lower()
                    mac_vendor = address.get("vendor", "")
            if not ipv4:
                continue

            hostname = ""
            hostnames = host.find("hostnames")
            if hostnames is not None:
                preferred = hostnames.find("hostname")
                if preferred is not None:
                    hostname = preferred.get("name", "")

            ports: list[dict[str, Any]] = []
            ports_element = host.find("ports")
            if ports_element is not None:
                for port in ports_element.findall("port"):
                    state = port.find("state")
                    if state is not None and state.get("state") != "open":
                        continue
                    service = port.find("service")
                    scripts = {
                        script.get("id", ""): script.get("output", "")
                        for script in port.findall("script")
                        if script.get("id")
                    }
                    service_data: dict[str, Any] = {}
                    if service is not None:
                        for key in (
                            "name",
                            "product",
                            "version",
                            "extrainfo",
                            "ostype",
                            "method",
                            "conf",
                            "tunnel",
                            "hostname",
                            "devicetype",
                        ):
                            value = service.get(key)
                            if value:
                                service_data[key] = value
                        cpes = [
                            cpe.text.strip()
                            for cpe in service.findall("cpe")
                            if cpe.text and cpe.text.strip()
                        ]
                        if cpes:
                            service_data["cpe"] = cpes

                    port_row = {
                        "protocol": port.get("protocol", ""),
                        "port": int(port.get("portid", "0")),
                        "state": "open",
                        "reason": state.get("reason", "") if state is not None else "",
                        "service": service_data,
                    }
                    if scripts:
                        port_row["scripts"] = scripts
                    ports.append(port_row)

            host_scripts: dict[str, str] = {}
            hostscript = host.find("hostscript")
            if hostscript is not None:
                host_scripts = {
                    script.get("id", ""): script.get("output", "")
                    for script in hostscript.findall("script")
                    if script.get("id")
                }

            os_data = cls._parse_os(host.find("os"))
            uptime_element = host.find("uptime")
            uptime = None
            if uptime_element is not None:
                uptime = {
                    "seconds": int(uptime_element.get("seconds", "0") or 0),
                    "lastboot": uptime_element.get("lastboot", ""),
                }
            distance_element = host.find("distance")
            distance = None
            if distance_element is not None and distance_element.get("value"):
                try:
                    distance = int(distance_element.get("value", "0"))
                except ValueError:
                    distance = None

            trace = []
            trace_element = host.find("trace")
            if trace_element is not None:
                for hop in trace_element.findall("hop"):
                    trace.append(
                        {
                            "ttl": int(hop.get("ttl", "0") or 0),
                            "ip": hop.get("ipaddr", ""),
                            "rtt_ms": cls._float_or_none(hop.get("rtt")),
                            "hostname": hop.get("host", ""),
                        }
                    )

            rows.append(
                {
                    "ip": ipv4,
                    "hostname": hostname,
                    "hostnames": [{"name": name.get("name", ""), "type": name.get("type", "")}
                                  for name in host.findall("hostnames/hostname") if name.get("name")],
                    "mac": mac,
                    "mac_vendor": mac_vendor,
                    "os": os_data,
                    "uptime": uptime,
                    "distance": distance,
                    "ports": sorted(
                        ports, key=lambda item: (item["protocol"], item["port"])
                    ),
                    "host_scripts": host_scripts,
                    "trace": trace,
                }
            )
        return sorted(rows, key=lambda row: int(ipaddress.ip_address(row["ip"])))

    # Parse os.
    @staticmethod
    def _parse_os(os_element: ET.Element | None) -> dict[str, Any] | None:
        if os_element is None:
            return None
        matches = os_element.findall("osmatch")
        if not matches:
            return None

        # Produce accuracy for network discovery.
        def accuracy(element: ET.Element) -> int:
            try:
                return int(element.get("accuracy", "0"))
            except ValueError:
                return 0

        best = max(matches, key=accuracy)
        classes = []
        for osclass in best.findall("osclass"):
            item: dict[str, Any] = {}
            for key in ("type", "vendor", "osfamily", "osgen", "accuracy"):
                value = osclass.get(key)
                if value:
                    item[key] = value
            cpes = [
                cpe.text.strip()
                for cpe in osclass.findall("cpe")
                if cpe.text and cpe.text.strip()
            ]
            if cpes:
                item["cpe"] = cpes
            classes.append(item)
        return {
            "name": best.get("name", ""),
            "accuracy": accuracy(best),
            "classes": classes,
        }

    # Produce float or none for network discovery.
    @staticmethod
    def _float_or_none(value: str | None) -> float | None:
        if value in (None, ""):
            return None
        try:
            return float(value)
        except ValueError:
            return None
