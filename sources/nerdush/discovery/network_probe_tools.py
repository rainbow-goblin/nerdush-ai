from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import math
import re
import shlex
import socket
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from nerdush.config import NetworkDiscoverySettings, TopologySettings
from nerdush.discovery.linux_openssh import (
    SSHCommandResult,
    execute_local_command,
    execute_ssh_command,
    resolve_linux_target,
    inventory_all_targets,
)

NETWORK_PROBES = frozenset({"ping", "mtr", "tracepath", "tcp", "http", "tls", "dns"})
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,253}$")
_PATH_RE = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:@%/?-]{0,511}$")
_RELEASE_LOCK = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


class NetworkProbeService:
    """Cached, bounded path diagnostics from the container or one Linux host."""

    # Initialize NetworkProbeService from the supplied settings and collaborators.
    def __init__(
        self,
        redis_client: Any,
        topology: TopologySettings,
        discovery: NetworkDiscoverySettings,
    ) -> None:
        self.redis = redis_client
        self.settings = topology
        self.discovery = discovery
        self.prefix = f"{topology.redis_prefix.rstrip(':')}:network-probes:v1"
        self._semaphore = asyncio.Semaphore(topology.network_probe_global_concurrency)

    # Produce query for discovery observations.
    # Collector output is parsed into allow-listed observations before it can enter
    # topology normalization.
    async def query(
        self,
        target: str,
        probe: str,
        *,
        source: str = "monitoring",
        port: int = 0,
        path: str = "/",
        scheme: str = "https",
        count: int = 4,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        selected_probe = str(probe).strip().lower()
        if selected_probe not in NETWORK_PROBES:
            raise ValueError(f"unsupported network probe: {probe}")
        safe_target = await asyncio.to_thread(self._validate_target, target)
        safe_source = str(source).strip() or "monitoring"
        remote = None
        if safe_source != "monitoring":
            remote = await asyncio.to_thread(
                resolve_linux_target,
                self.settings.runtime_inventory_path,
                safe_source,
                settings=self.settings,
            )
            if remote is None:
                return {
                    "error": "network_probe_source_not_found",
                    "source": safe_source,
                }
            safe_source = remote.name
        selected_port = self._validate_port(selected_probe, port, scheme)
        selected_count = max(1, min(int(count), self.settings.network_probe_max_count))
        selected_scheme = str(scheme).strip().lower()
        if selected_scheme not in {"http", "https"}:
            raise ValueError("scheme must be http or https")
        if not _PATH_RE.fullmatch(path) or ".." in path:
            raise ValueError("path must be one bounded absolute HTTP path")
        arguments = {
            "source": safe_source,
            "target": safe_target,
            "probe": selected_probe,
            "port": selected_port,
            "path": path,
            "scheme": selected_scheme,
            "count": selected_count,
        }
        fingerprint = hashlib.sha256(
            json.dumps(arguments, sort_keys=True).encode()
        ).hexdigest()[:32]
        cache_key = f"{self.prefix}:cache:{fingerprint}"
        if not force_refresh and (cached := await self._cached(cache_key)) is not None:
            return cached

        token = uuid.uuid4().hex
        query_lock = f"{self.prefix}:singleflight:{fingerprint}"
        if not await self.redis.set(
            query_lock, token, nx=True, ex=self.settings.network_probe_lock_ttl_seconds
        ):
            shared = await self._wait_for_cache(cache_key)
            return shared or {
                "error": "network_probe_in_progress",
                "retry_after_seconds": self.settings.network_probe_singleflight_wait_seconds,
            }
        route_key = hashlib.sha256(f"{safe_source}|{safe_target}".encode()).hexdigest()[
            :24
        ]
        route_lock = f"{self.prefix}:route-lock:{route_key}"
        cooldown_key = f"{self.prefix}:cooldown:{route_key}"
        route_acquired = False
        attempted = False
        try:
            route_acquired = bool(
                await self.redis.set(
                    route_lock,
                    token,
                    nx=True,
                    ex=self.settings.network_probe_lock_ttl_seconds,
                )
            )
            if not route_acquired:
                return {"error": "network_probe_route_busy", **arguments}
            cooldown_ms = await self.redis.pttl(cooldown_key)
            if cooldown_ms is not None and int(cooldown_ms) > 0:
                return {
                    "error": "network_probe_rate_limited",
                    "retry_after_seconds": round(int(cooldown_ms) / 1000, 3),
                    "force_refresh_bypasses_rate_limit": False,
                    **arguments,
                }
            command = build_network_probe_command(
                selected_probe,
                safe_target,
                port=selected_port,
                path=path,
                scheme=selected_scheme,
                count=selected_count,
                max_hops=self.settings.network_probe_max_hops,
            )
            attempted = True
            async with self._semaphore:
                if remote is None:
                    execution = await asyncio.to_thread(
                        execute_local_command,
                        command,
                        timeout_seconds=self.settings.network_probe_timeout_seconds,
                        max_output_bytes=self.settings.network_probe_max_result_chars,
                    )
                else:
                    execution = await asyncio.to_thread(
                        execute_ssh_command,
                        remote,
                        command,
                        settings=self.settings,
                        timeout_seconds=self.settings.network_probe_timeout_seconds,
                        max_output_bytes=self.settings.network_probe_max_result_chars,
                    )
            result = self._result(arguments, command, execution)
            await self.redis.set(
                cache_key,
                json.dumps(result, ensure_ascii=False),
                ex=self.settings.network_probe_cache_ttl_seconds,
            )
            return result
        finally:
            if route_acquired and attempted:
                await self.redis.set(
                    cooldown_key,
                    token,
                    px=max(
                        1,
                        math.ceil(
                            self.settings.network_probe_min_interval_seconds * 1000
                        ),
                    ),
                )
            if route_acquired:
                await self.redis.eval(_RELEASE_LOCK, 1, route_lock, token)
            await self.redis.eval(_RELEASE_LOCK, 1, query_lock, token)

    # Validate target.
    def _validate_target(self, target: str) -> str:
        selected = str(target).strip().lower().rstrip(".")
        if not _HOST_RE.fullmatch(selected) or selected.startswith("-"):
            raise ValueError("invalid network probe target")
        networks = [ipaddress.ip_network(item.cidr) for item in self.discovery.networks]
        inventory_targets = resolve_inventory_targets(self.settings.runtime_inventory_path)
        inventory_match = next(
            (
                item
                for item in inventory_targets
                if selected
                in {item.name.strip().lower().rstrip("."), item.host.strip().lower().rstrip(".")}
            ),
            None,
        )
        # An inventory alias such as ex4550-01 is not necessarily resolvable in
        # the bot container. Prefer its declared internal address before DNS.
        if inventory_match is not None:
            selected = inventory_match.host.strip().lower().rstrip(".")
        try:
            address = ipaddress.ip_address(selected)
        except ValueError:
            suffix_allowed = any(
                selected == suffix or selected.endswith(f".{suffix}")
                for suffix in self.settings.network_probe_allowed_dns_suffixes
            )
            if not suffix_allowed and inventory_match is None:
                raise ValueError("target hostname is outside the configured allow-list")
            try:
                addresses = {
                    ipaddress.ip_address(item[4][0])
                    for item in socket.getaddrinfo(
                        selected, None, type=socket.SOCK_STREAM
                    )
                }
            except socket.gaierror as exc:
                raise ValueError("target hostname cannot be resolved") from exc
            if not addresses or any(
                not any(addr in net for net in networks) for addr in addresses
            ):
                raise ValueError("target hostname resolves outside discovered networks")
        else:
            if not any(address in network for network in networks):
                raise ValueError("target address is outside discovered networks")
        return selected

    # Validate port.
    def _validate_port(self, probe: str, port: int, scheme: str) -> int:
        selected = int(port or (443 if scheme == "https" else 80))
        if probe in {"ping", "mtr", "tracepath", "dns"}:
            return 0
        if selected not in self.settings.network_probe_allowed_ports:
            raise ValueError("port is outside topology.network_probe_allowed_ports")
        return selected

    # Produce result for discovery observations.
    def _result(
        self, arguments: dict[str, Any], command: str, execution: SSHCommandResult
    ) -> dict[str, Any]:
        epoch = time.time()
        return {
            **arguments,
            "source_type": "local"
            if arguments["source"] == "monitoring"
            else "openssh",
            "collected_at": datetime.fromtimestamp(epoch, timezone.utc).isoformat(),
            "collected_epoch": epoch,
            "cache_hit": False,
            "success": execution.returncode == 0,
            "returncode": execution.returncode,
            "output": (execution.stdout or execution.stderr)[
                : self.settings.network_probe_max_result_chars
            ],
            "truncated": execution.truncated,
            "command_profile": command.split()[0],
        }

    # Produce cached for discovery observations.
    async def _cached(self, key: str) -> dict[str, Any] | None:
        raw = await self.redis.get(key)
        if not raw:
            return None
        result = json.loads(raw)
        result["cache_hit"] = True
        result["cache_age_seconds"] = round(
            max(0.0, time.time() - float(result.get("collected_epoch", 0))), 3
        )
        return result

    # Wait for for cache.
    async def _wait_for_cache(self, key: str) -> dict[str, Any] | None:
        deadline = (
            time.monotonic() + self.settings.network_probe_singleflight_wait_seconds
        )
        while time.monotonic() < deadline:
            if (cached := await self._cached(key)) is not None:
                return cached
            await asyncio.sleep(0.2)
        return None


# Resolve inventory targets.
def resolve_inventory_targets(path: str):
    try:
        return inventory_all_targets(path)
    except OSError:
        return []


# Handle the Telegram /build_network_probe command.
def build_network_probe_command(
    probe: str,
    target: str,
    *,
    port: int,
    path: str,
    scheme: str,
    count: int,
    max_hops: int,
) -> str:
    host = shlex.quote(target)
    if probe == "ping":
        return f"ping -n -c {count} -W 2 {host}"
    if probe == "mtr":
        return (
            f"mtr --report --no-dns --report-cycles {count} --max-ttl {max_hops} {host}"
        )
    if probe == "tracepath":
        return f"tracepath -n -m {max_hops} {host}"
    if probe == "tcp":
        return f"nc -vz -w 5 {host} {port}"
    if probe == "http":
        url = shlex.quote(f"{scheme}://{target}:{port}{path}")
        return f"curl -kfsS --max-time 10 -o /dev/null -w '%{{json}}\\n' {url}"
    if probe == "tls":
        endpoint = shlex.quote(f"{target}:{port}")
        servername = shlex.quote(target)
        return f"openssl s_client -brief -connect {endpoint} -servername {servername} </dev/null"
    return f"getent ahosts {host}"
