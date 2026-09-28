from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import shlex
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import regex as timeout_regex

from nerdush.config import TopologySettings
from nerdush.discovery.linux_openssh import (
    LinuxConnectionConfigError,
    LinuxTarget,
    execute_ssh_command,
    inventory_linux_targets,
    resolve_linux_target,
)

LINUX_OPERATIONS = frozenset(
    {
        "system",
        "hardware",
        "cpu",
        "memory",
        "pressure",
        "network",
        "storage",
        "cgroups",
        "link",
        "network_stack",
        "sockets",
        "firewall",
        "conntrack",
        "services",
        "timers",
        "virtualization",
        "lldp",
        "checkmk_agent",
        "log_anomalies",
        "zfs",
    }
)
STABLE_OPERATIONS = frozenset({"hardware"})
_INTERFACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}$")
_DEVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_FILE_MARKER_RE = re.compile(r"^@@NERDUSH_FILE:(/.+)@@$")
_COMMAND_MARKER_RE = re.compile(r"^@@NERDUSH_COMMAND:([a-z0-9_-]+)@@$")
logger = logging.getLogger(__name__)

_IDENTITY_MARKER = "@@NERDUSH_IDENTITY@@"
_UNAVAILABLE = "@@NERDUSH_UNAVAILABLE@@"
_LOG_SELECTOR_MAX_QUERY = 160
_LOG_SELECTOR_MAX_REGEX = 2048
_LOG_REGEX_LINE_TIMEOUT_SECONDS = 0.01
_LOG_REGEX_TOTAL_TIMEOUT_SECONDS = 0.25
_LOG_TIMESTAMP_RE = re.compile(r"^(?P<timestamp>\d{4}-\d{2}-\d{2}T\S+)\s+")
_LOG_PATTERNS = (
    (
        "kernel_crash",
        "critical",
        "kernel",
        re.compile(
            r"(?:\bkernel panic|\bpanic - not syncing|\boops:|\bkernel bug|\bBUG:\s|"
            r"\bunable to handle kernel|\bgeneral protection fault|\binvalid opcode)",
            re.IGNORECASE,
        ),
    ),
    (
        "kernel_lockup",
        "critical",
        "kernel",
        re.compile(
            r"\b(?:hard lockup|soft lockup|hung task|blocked for more than|"
            r"rcu.*stall|watchdog.*lockup)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "out_of_memory",
        "critical",
        "memory",
        re.compile(
            r"\b(?:out of memory|oom-kill|oom_reaper|killed process \d+|"
            r"memory cgroup out of memory|page allocation failure)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "storage_io_failure",
        "critical",
        "storage",
        re.compile(
            r"\b(?:unrecovered read error|medium error|I/O error|buffer I/O|"
            r"blk_update_request|end_request:.*error|critical medium error|"
            r"device offline|rejecting I/O|nvme.*(?:timeout|reset|abort|fatal))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "filesystem_corruption",
        "critical",
        "filesystem",
        re.compile(
            r"(?:\bEXT[234]-fs error|\bXFS.*(?:corrupt|shutdown|forced shutdown)|"
            r"\bBTRFS.*(?:error|corrupt)|\bfilesystem.*(?:corrupt|read-only)|"
            r"\bremounting filesystem read-only|\bjournal has aborted|"
            r"\bmetadata corruption|\bstructure needs cleaning)",
            re.IGNORECASE,
        ),
    ),
    (
        "raid_or_pool_failure",
        "critical",
        "storage",
        re.compile(
            r"(?:\bfail event detected on md device|\bmd.*degraded|"
            r"\braid.*(?:degraded|fail)|\bdisk failure on|\bno active raid devices|"
            r"\bzfs.*(?:faulted|unrecoverable|uncorrectable|suspended)|"
            r"\bpool.*(?:degraded|faulted))",
            re.IGNORECASE,
        ),
    ),
    (
        "hardware_uncorrectable",
        "critical",
        "hardware",
        re.compile(
            r"(?:\bmachine check exception|\bmce:.*(?:fatal|uncorrect)|"
            r"\[hardware error\]|\bhardware error|\bprocessor context corrupt|"
            r"\bedac.*uncorrect|\buncorrectable ecc|"
            r"\baer:.*(?:fatal|uncorrect)|\bcan't recover|"
            r"\bpcie bus error.*severity=fatal)",
            re.IGNORECASE,
        ),
    ),
    (
        "thermal_or_power_critical",
        "critical",
        "hardware",
        re.compile(
            r"\b(?:critical temperature|thermal.*critical|overheat|"
            r"temperature above threshold|power supply.*(?:failed|failure)|"
            r"voltage.*critical)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "resource_exhaustion",
        "critical",
        "resource",
        re.compile(
            r"\b(?:nf_conntrack: table full|neighbor table overflow|"
            r"no space left on device|device-mapper: thin:.*no free space|"
            r"too many open files|cannot allocate memory|fork: resource unavailable)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cluster_availability",
        "critical",
        "cluster",
        re.compile(
            r"\b(?:quorum lost|lost quorum|split.brain|fencing failed|"
            r"all paths down|no active slave|cluster.*(?:fatal|failed))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "link_instability",
        "critical",
        "network",
        re.compile(
            r"(?:\bflip flop|\blink status flip|\bcarrier lost.*bond|"
            r"\bbond.*no active slave)",
            re.IGNORECASE,
        ),
    ),
    (
        "packet_filter_drop",
        "warning",
        "network",
        re.compile(
            r"(?:kernel:\s*(?:INPUT|OUTPUT|FORWARD)[: ]|\bnetfilter.*drop)",
            re.IGNORECASE,
        ),
    ),
    (
        "disk_health_warning",
        "warning",
        "storage",
        re.compile(
            r"(?:\bsmartd\b|\bcurrently unreadable \(pending\) sectors|"
            r"\boffline uncorrectable sectors|\bself-test.*(?:failed|error)|"
            r"\bfailing_now)",
            re.IGNORECASE,
        ),
    ),
    (
        "hardware_topology_change",
        "info",
        "change",
        re.compile(
            r"(?:\battached scsi (?:disk|removable disk)|"
            r"\bchanged ethernet address|\bnew (?:usb|high-speed usb) device|"
            r"\bdetected capacity change)",
            re.IGNORECASE,
        ),
    ),
    (
        "process_crash",
        "warning",
        "process",
        re.compile(
            r"\b(?:segfault|core dumped|dumped core|general protection rip|"
            r"assertion.*failed|aborted \(core dumped\))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "service_failure",
        "warning",
        "service",
        re.compile(
            r"\b(?:failed to (?:start|stop|reload|mount)|unit .* failed|"
            r"main process exited|start request repeated too quickly|"
            r"start-limit-hit|dependency failed for|watchdog timeout|unhealthy)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "storage_warning",
        "warning",
        "storage",
        re.compile(
            r"\b(?:smartd.*(?:warning|failure|failed)|predictive failure|"
            r"ata.*(?:hard resetting link|soft reset failed|failed command)|"
            r"device-mapper: thin:.*low water mark|mdadm.*rebuild.*event|"
            r"disk.*(?:degraded|failing)|scsi.*resetting)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "network_failure",
        "warning",
        "network",
        re.compile(
            r"\b(?:NETDEV WATCHDOG|transmit queue.*timed out|link is down|"
            r"carrier lost|nic.*reset|firmware.*hang|tx timeout|"
            r"duplicate address|martian source|network is unreachable|"
            r"connection timed out|connection reset by peer)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "authentication_or_integrity",
        "warning",
        "security",
        re.compile(
            r"\b(?:authentication failure|failed password|invalid user|"
            r"corrupted mac on input|possible break-in|pam_.*failure|"
            r"sudo:.*(?:incorrect password|authentication failure)|"
            r"host key verification failed)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "access_denied",
        "warning",
        "security",
        re.compile(
            r"\b(?:avc:.*denied|apparmor=.*DENIED|permission denied|"
            r"operation not permitted|audit.*(?:denied|failed))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "time_sync_failure",
        "warning",
        "time",
        re.compile(
            r"\b(?:clock.*(?:jump|stepped backwards)|time sync.*(?:lost|failed)|"
            r"ntp.*(?:unsynchron|no suitable source|timed out)|"
            r"chronyd.*(?:can't synchronise|no selectable sources))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "name_resolution_failure",
        "warning",
        "dns",
        re.compile(
            r"\b(?:temporary failure in name resolution|name or service not known|"
            r"dns.*(?:timeout|servfail|failed)|resolver.*failed)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "container_orchestration",
        "warning",
        "container",
        re.compile(
            r"\b(?:CrashLoopBackOff|ImagePullBackOff|node not ready|"
            r"eviction manager|diskpressure|memorypressure|kubelet.*failed|"
            r"containerd.*(?:error|failed)|docker.*(?:error|failed))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "generic_failure",
        "warning",
        "system",
        re.compile(
            r"\b(?:critical|fatal|panic|error|failed|failure|corrupt|"
            r"degraded|unrecoverable|unexpected exception)\b",
            re.IGNORECASE,
        ),
    ),
)
_RELEASE_LOCK = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


@dataclass(frozen=True)
class LinuxProbe:
    operation: str
    selector: str
    command: str


def _observed_identity(output: Any) -> str:
    """Read the hardware uuid the answering machine reported, if any."""
    text = getattr(output, "stdout", None) or str(output or "")
    marker = text.find(_IDENTITY_MARKER)
    if marker < 0:
        return ""
    tail = text[marker + len(_IDENTITY_MARKER) :].lstrip("\r\n")
    value = tail.splitlines()[0].strip() if tail else ""
    return "" if value.startswith("@@") else value


def identity_warning(expected: str, observed: str) -> str:
    """Describe an identity mismatch in words a person can act on.

    The connection is not blocked: the address was reached and the reply is
    real. What is uncertain is whose reply it is, and that must be said rather
    than hidden.
    """
    wanted = str(expected or "").strip().lower()
    seen = str(observed or "").strip().lower()
    if not wanted or not seen or wanted == seen:
        return ""
    return (
        "machine identity does not match the topology: expected hardware uuid "
        f"{wanted}, the host that answered reported {seen}"
    )


class LinuxProcService:
    """Cached and rate-limited fixed Linux diagnostics over direct OpenSSH."""

    # Initialize LinuxProcService from the supplied settings and collaborators.
    def __init__(self, redis_client: Any, settings: TopologySettings) -> None:
        self.redis = redis_client
        self.settings = settings
        self.prefix = f"{settings.redis_prefix.rstrip(':')}:linux-proc-tools:v1"
        self._semaphore = asyncio.Semaphore(settings.linux_proc_tool_global_concurrency)
        self._pending: dict[str, list[tuple[str, str, bool, tuple[str, ...], str, LinuxTarget, asyncio.Future]]] = defaultdict(list)
        self._pending_lock = asyncio.Lock()

    # Produce query for discovery observations.
    # Collector output is parsed into allow-listed observations before it can enter
    # topology normalization.
    async def query(
        self,
        host: str,
        operation: str,
        *,
        selector: str = "",
        force_refresh: bool = False,
        aliases: Iterable[str] = (),
        expected_uuid: str = "",
        _coalesced: bool = False,
        _resolved_target: LinuxTarget | None = None,
    ) -> dict[str, Any]:
        selected_operation = str(operation).strip().lower()
        probe = build_linux_probe(
            selected_operation,
            selector=selector,
            max_file_bytes=self.settings.linux_proc_tool_max_file_bytes,
            zfs_max_dataset_records=self.settings.zfs_tool_max_dataset_records,
            zfs_max_snapshot_records=self.settings.zfs_tool_max_snapshot_records,
            zfs_max_property_datasets=self.settings.zfs_tool_max_property_datasets,
        )
        try:
            target = _resolved_target or await asyncio.to_thread(
                resolve_linux_target,
                self.settings.runtime_inventory_path,
                host,
                settings=self.settings,
                aliases=tuple(aliases),
            )
        except LinuxConnectionConfigError as exc:
            return {
                "error": exc.code,
                "host": host,
                "canonical_host": exc.host,
                "detail": exc.detail[:300],
            }
        except OSError as exc:
            return {
                "error": "linux_inventory_unavailable",
                "host": host,
                "detail": str(exc)[:300],
            }
        if target is None:
            return {
                "error": "linux_host_not_found_or_ambiguous",
                "host": host,
            }

        arguments = {
            "host": target.name,
            "address": target.host,
            "operation": selected_operation,
            "selector": probe.selector,
        }
        fingerprint = hashlib.sha256(
            json.dumps(arguments, sort_keys=True).encode("utf-8")
        ).hexdigest()[:32]
        cache_key = f"{self.prefix}:cache:{fingerprint}"
        if not force_refresh:
            cached = await self._cached(cache_key)
            if cached is not None:
                return cached
        if not _coalesced:
            return await self._queue_query(
                host, selected_operation, probe.selector, force_refresh,
                tuple(aliases), expected_uuid, target,
            )

        token = uuid.uuid4().hex
        query_lock = f"{self.prefix}:singleflight:{fingerprint}"
        acquired = await self.redis.set(
            query_lock,
            token,
            nx=True,
            ex=self.settings.linux_proc_tool_lock_ttl_seconds,
        )
        if not acquired:
            shared = await self._wait_for_cache(cache_key)
            if shared is not None:
                return shared
            return {
                "error": "linux_query_in_progress",
                "host": target.name,
                "operation": selected_operation,
                "retry_after_seconds": (
                    self.settings.linux_proc_tool_singleflight_wait_seconds
                ),
            }

        host_lock = f"{self.prefix}:host-lock:{target.host}"
        cooldown_key = f"{self.prefix}:cooldown:{target.host}"
        host_lock_acquired = False
        session_attempted = False
        try:
            host_wait_deadline = (
                time.monotonic()
                + self.settings.linux_proc_tool_host_lock_wait_seconds
            )
            while not host_lock_acquired:
                host_lock_acquired = bool(
                    await self.redis.set(
                        host_lock,
                        token,
                        nx=True,
                        ex=self.settings.linux_proc_tool_lock_ttl_seconds,
                    )
                )
                if host_lock_acquired:
                    break
                remaining = host_wait_deadline - time.monotonic()
                if remaining <= 0:
                    lock_ms = await self.redis.pttl(host_lock)
                    return {
                        "error": "linux_host_busy",
                        "host": target.name,
                        "operation": selected_operation,
                        "retry_after_seconds": (
                            round(int(lock_ms) / 1000, 3)
                            if lock_ms is not None and int(lock_ms) > 0
                            else None
                        ),
                    }
                await asyncio.sleep(min(0.1, remaining))
            cooldown_ms = await self.redis.pttl(cooldown_key)
            if cooldown_ms is not None and int(cooldown_ms) > 0:
                return {
                    "error": "linux_rate_limited",
                    "host": target.name,
                    "operation": selected_operation,
                    "retry_after_seconds": round(int(cooldown_ms) / 1000, 3),
                    "force_refresh_bypasses_rate_limit": False,
                }

            session_attempted = True
            async with self._semaphore:
                command_result = await asyncio.to_thread(
                    execute_linux_probe,
                    target,
                    probe,
                    settings=self.settings,
                )
            files = parse_probe_output(command_result)
            observed_uuid = _observed_identity(command_result)
            data = normalise_probe_data(
                selected_operation,
                files,
                selector=probe.selector,
                zfs_max_dataset_records=self.settings.zfs_tool_max_dataset_records,
                zfs_max_snapshot_records=self.settings.zfs_tool_max_snapshot_records,
                zfs_max_property_datasets=self.settings.zfs_tool_max_property_datasets,
            )
            collected_epoch = time.time()
            result = {
                "host": target.name,
                "address": target.host,
                "source": "openssh-fixed-readonly",
                "operation": selected_operation,
                "selector": (
                    _parse_log_selector(probe.selector)
                    if selected_operation == "log_anomalies"
                    else probe.selector or None
                ),
                "collected_at": datetime.fromtimestamp(
                    collected_epoch, tz=timezone.utc
                ).isoformat(),
                "collected_epoch": collected_epoch,
                "cache_hit": False,
                "data": data,
            }
            if warning := identity_warning(expected_uuid, observed_uuid):
                result["identity_warning"] = warning
                logger.warning(
                    "LINUX_IDENTITY_MISMATCH host=%s address=%s expected=%s observed=%s",
                    target.name,
                    target.host,
                    expected_uuid,
                    observed_uuid,
                )
            ttl = _probe_cache_ttl(
                selected_operation,
                probe.selector,
                settings=self.settings,
            )
            await self.redis.set(
                cache_key,
                json.dumps(result, ensure_ascii=False),
                ex=ttl,
            )
            return result
        finally:
            if host_lock_acquired and session_attempted:
                await self.redis.set(
                    cooldown_key,
                    token,
                    px=max(
                        1,
                        math.ceil(
                            self.settings.linux_proc_tool_min_interval_seconds * 1000
                        ),
                    ),
                )
            if host_lock_acquired:
                await self.redis.eval(_RELEASE_LOCK, 1, host_lock, token)
            await self.redis.eval(_RELEASE_LOCK, 1, query_lock, token)

    async def _queue_query(
        self, host: str, operation: str, selector: str, force: bool,
        aliases: tuple[str, ...], expected_uuid: str, target: LinuxTarget,
    ) -> dict[str, Any]:
        """Collect concurrent host requests before opening an SSH connection."""
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        async with self._pending_lock:
            pending = self._pending[host]
            pending.append((operation, selector, force, aliases, expected_uuid, target, future))
            if len(pending) == 1:
                asyncio.create_task(self._flush_host(host))
        return await future

    # Produce flush host for discovery observations.
    async def _flush_host(self, host: str) -> None:
        await asyncio.sleep(self.settings.linux_proc_tool_batch_window_seconds)
        async with self._pending_lock:
            pending = [item for item in self._pending.pop(host, [])
                       if not item[-1].cancelled()]
        if not pending:
            return
        try:
            unique: dict[tuple[str, str, str], tuple] = {}
            for item in pending:
                unique.setdefault((item[0], item[1], item[4]), item)
            selected = list(unique.values())
            if len(selected) == 1:
                operation, selector, force, aliases, uuid_expected, target, _ = selected[0]
                values = [await self.query(
                    host, operation, selector=selector, force_refresh=force,
                    aliases=aliases, expected_uuid=uuid_expected, _coalesced=True,
                    _resolved_target=target,
                )]
            else:
                values = await self._execute_host_bundle(host, selected)
            by_key = {key: value for key, value in zip(unique, values, strict=True)}
            results = [by_key[(item[0], item[1], item[4])] for item in pending]
        except Exception as exc:  # errors remain visible to each waiting caller
            results = [{"error": "linux_bundle_failed", "host": host,
                        "detail": str(exc)[:300]} for _ in pending]
        for result, (*_, future) in zip(results, pending, strict=True):
            if not future.done():
                future.set_result(result)

    async def _execute_host_bundle(self, host: str, pending: list[tuple]) -> list[dict[str, Any]]:
        """Run fixed validated probes over one OpenSSH session for this host."""
        probes = [build_linux_probe(
            operation, selector=selector,
            max_file_bytes=self.settings.linux_proc_tool_max_file_bytes,
            zfs_max_dataset_records=self.settings.zfs_tool_max_dataset_records,
            zfs_max_snapshot_records=self.settings.zfs_tool_max_snapshot_records,
            zfs_max_property_datasets=self.settings.zfs_tool_max_property_datasets,
        ) for operation, selector, *_ in pending]
        target = pending[0][5]
        token = uuid.uuid4().hex
        host_lock = f"{self.prefix}:host-lock:{target.host}"
        cooldown_key = f"{self.prefix}:cooldown:{target.host}"
        acquired = False
        attempted = False
        try:
            deadline = time.monotonic() + self.settings.linux_proc_tool_host_lock_wait_seconds
            while not acquired:
                acquired = bool(await self.redis.set(
                    host_lock, token, nx=True,
                    ex=self.settings.linux_proc_tool_lock_ttl_seconds,
                ))
                if acquired:
                    break
                if time.monotonic() >= deadline:
                    return [{"error": "linux_host_busy", "host": host} for _ in pending]
                await asyncio.sleep(0.1)
            cooldown_ms = await self.redis.pttl(cooldown_key)
            if cooldown_ms is not None and int(cooldown_ms) > 0:
                return [{"error": "linux_rate_limited", "host": host,
                         "retry_after_seconds": round(int(cooldown_ms) / 1000, 3)}
                        for _ in pending]
            command = "; ".join(
                f"printf '\\n@@NERDUSH_BUNDLE:{index}@@\\n'; {probe.command}"
                for index, probe in enumerate(probes)
            )
            attempted = True
            async with self._semaphore:
                output = await asyncio.to_thread(
                    execute_ssh_command, target, command, settings=self.settings,
                )
            if output.returncode != 0 or output.truncated:
                raise RuntimeError((output.stderr or "SSH bundle incomplete")[:300])
            chunks = re.split(r"(?m)^@@NERDUSH_BUNDLE:(\d+)@@\r?$", output.stdout)
            by_index = {int(chunks[index]): chunks[index + 1]
                        for index in range(1, len(chunks) - 1, 2)}
            results = []
            for index, (probe, item) in enumerate(zip(probes, pending, strict=True)):
                operation, _, _, _, uuid_expected, _, _ = item
                chunk = by_index.get(index)
                if not chunk:
                    results.append({"error": "linux_bundle_incomplete", "host": host,
                                    "operation": operation})
                    continue
                data = normalise_probe_data(
                    operation, parse_probe_output(chunk), selector=probe.selector,
                    zfs_max_dataset_records=self.settings.zfs_tool_max_dataset_records,
                    zfs_max_snapshot_records=self.settings.zfs_tool_max_snapshot_records,
                    zfs_max_property_datasets=self.settings.zfs_tool_max_property_datasets,
                )
                epoch = time.time()
                result = {"host": target.name, "address": target.host,
                          "source": "openssh-fixed-readonly", "operation": operation,
                          "selector": probe.selector or None,
                          "collected_at": datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(),
                          "collected_epoch": epoch, "cache_hit": False, "data": data}
                if warning := identity_warning(uuid_expected, _observed_identity(chunk)):
                    result["identity_warning"] = warning
                arguments = {"host": target.name, "address": target.host,
                             "operation": operation, "selector": probe.selector}
                fingerprint = hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()[:32]
                ttl = _probe_cache_ttl(operation, probe.selector, settings=self.settings)
                await self.redis.set(f"{self.prefix}:cache:{fingerprint}",
                                     json.dumps(result, ensure_ascii=False), ex=ttl)
                results.append(result)
            return results
        finally:
            if acquired and attempted:
                await self.redis.set(cooldown_key, token, px=max(
                    1, math.ceil(self.settings.linux_proc_tool_min_interval_seconds * 1000)))
            if acquired:
                await self.redis.eval(_RELEASE_LOCK, 1, host_lock, token)

    # Produce cached for discovery observations.
    async def _cached(self, key: str) -> dict[str, Any] | None:
        raw = await self.redis.get(key)
        if not raw:
            return None
        result = json.loads(raw)
        result["cache_hit"] = True
        result["cache_age_seconds"] = round(
            max(0.0, time.time() - float(result.get("collected_epoch", 0))),
            3,
        )
        return result

    # Wait for for cache.
    async def _wait_for_cache(self, key: str) -> dict[str, Any] | None:
        deadline = (
            time.monotonic() + self.settings.linux_proc_tool_singleflight_wait_seconds
        )
        while time.monotonic() < deadline:
            cached = await self._cached(key)
            if cached is not None:
                return cached
            await asyncio.sleep(0.2)
        return None


def _probe_cache_ttl(
    operation: str,
    selector: str,
    *,
    settings: TopologySettings,
) -> int:
    """Return the configured freshness budget for one fixed read-only probe."""
    if operation == "zfs":
        view = _parse_zfs_selector(
            selector,
            max_dataset_records=settings.zfs_tool_max_dataset_records,
            max_snapshot_records=settings.zfs_tool_max_snapshot_records,
            max_property_datasets=settings.zfs_tool_max_property_datasets,
        )["view"]
        return (
            settings.zfs_tool_stable_cache_ttl_seconds
            if view == "properties"
            else settings.zfs_tool_dynamic_cache_ttl_seconds
        )
    return (
        settings.linux_proc_tool_stable_cache_ttl_seconds
        if operation in STABLE_OPERATIONS
        else settings.linux_proc_tool_cache_ttl_seconds
    )


# Produce target from inventory for discovery observations.
def target_from_inventory(path: str | Path, host: str) -> LinuxTarget | None:
    needle = str(host).strip().lower()
    matches = [
        target
        for target in inventory_linux_targets(path)
        if needle in {target.name.lower(), target.host.lower()}
    ]
    return matches[0] if len(matches) == 1 else None


# Build linux probe.
def build_linux_probe(
    operation: str,
    *,
    selector: str = "",
    max_file_bytes: int = 32_768,
    zfs_max_dataset_records: int = 100,
    zfs_max_snapshot_records: int = 200,
    zfs_max_property_datasets: int = 50,
) -> LinuxProbe:
    selected_operation = str(operation).strip().lower()
    if selected_operation not in LINUX_OPERATIONS:
        raise ValueError(f"unsupported read-only Linux operation: {operation}")
    selected = str(selector).strip()
    if selected_operation in {"network", "link"} and selected:
        if not _INTERFACE_RE.fullmatch(selected):
            raise ValueError("network selector must be one exact interface")
    elif selected_operation == "link" and not selected:
        raise ValueError("link requires one exact interface")
    elif selected_operation == "storage" and selected:
        if not _DEVICE_RE.fullmatch(selected):
            raise ValueError("storage selector must be one exact block device")
    elif selected_operation == "log_anomalies":
        _parse_log_selector(selected)
    elif selected_operation == "zfs":
        _parse_zfs_selector(
            selected,
            max_dataset_records=zfs_max_dataset_records,
            max_snapshot_records=zfs_max_snapshot_records,
            max_property_datasets=zfs_max_property_datasets,
        )
    elif selected:
        raise ValueError(f"{selected_operation} does not accept a selector")

    command = _probe_script(
        selected_operation,
        selected,
        max_file_bytes=max_file_bytes,
        zfs_max_dataset_records=zfs_max_dataset_records,
        zfs_max_snapshot_records=zfs_max_snapshot_records,
        zfs_max_property_datasets=zfs_max_property_datasets,
    )
    return LinuxProbe(selected_operation, selected, command)


# Probe script.
def _probe_script(
    operation: str,
    selector: str,
    *,
    max_file_bytes: int,
    zfs_max_dataset_records: int = 100,
    zfs_max_snapshot_records: int = 200,
    zfs_max_property_datasets: int = 50,
) -> str:
    limit = max(1024, min(int(max_file_bytes), 262_144))
    prefix = (
        "LC_ALL=C; export LC_ALL; "
        'emit(){ p="$1"; printf \'@@NERDUSH_FILE:%s@@\\n\' "$p"; '
        f'if [ -r "$p" ]; then head -c {limit} "$p"; printf \'\\n\'; '
        f"else printf '{_UNAVAILABLE}\\n'; fi; }}; "
        'run(){ n="$1"; shift; printf \'@@NERDUSH_COMMAND:%s@@\\n\' "$n"; '
        f"\"$@\" 2>&1 | head -c {limit}; printf '\\n'; }}; "
        # One cheap file read that says which machine actually answered. Reading
        # it costs nothing and is the only value in the reply tied to the
        # hardware rather than to the address that was dialled.
        f"printf '{_IDENTITY_MARKER}\\n'; "
        "cat /sys/class/dmi/id/product_uuid 2>/dev/null "
        "|| printf '@@NERDUSH_UNAVAILABLE@@'; printf '\\n'; "
    )
    constants: dict[str, tuple[str, ...]] = {
        "system": (
            "/proc/uptime",
            "/proc/loadavg",
            "/proc/sys/kernel/hostname",
            "/proc/sys/kernel/osrelease",
            "/proc/version",
            "/proc/sys/kernel/random/boot_id",
            "/proc/1/cgroup",
        ),
        "hardware": (
            "/sys/class/dmi/id/sys_vendor",
            "/sys/class/dmi/id/product_name",
            "/sys/class/dmi/id/product_version",
            "/sys/class/dmi/id/product_serial",
            "/sys/class/dmi/id/product_uuid",
            "/sys/class/dmi/id/board_vendor",
            "/sys/class/dmi/id/board_name",
            "/sys/class/dmi/id/bios_vendor",
            "/sys/class/dmi/id/bios_version",
            "/proc/cpuinfo",
        ),
        "cpu": (
            "/proc/stat",
            "/proc/cpuinfo",
            "/proc/interrupts",
            "/proc/softirqs",
        ),
        "memory": (
            "/proc/meminfo",
            "/proc/vmstat",
        ),
        "pressure": (
            "/proc/pressure/cpu",
            "/proc/pressure/memory",
            "/proc/pressure/io",
        ),
        "cgroups": (
            "/proc/1/cgroup",
            "/proc/self/cgroup",
            "/sys/fs/cgroup/cpu.max",
            "/sys/fs/cgroup/cpu.stat",
            "/sys/fs/cgroup/memory.current",
            "/sys/fs/cgroup/memory.max",
            "/sys/fs/cgroup/memory.events",
            "/sys/fs/cgroup/io.stat",
            "/sys/fs/cgroup/pids.current",
            "/sys/fs/cgroup/pids.max",
        ),
    }
    if operation in constants:
        script = prefix + " ".join(
            f"emit {shlex.quote(path)};" for path in constants[operation]
        )
        if operation == "hardware":
            script += (
                " if command -v lspci >/dev/null 2>&1; then "
                "run pci_devices lspci -D -nn; fi; "
                "if command -v nvidia-smi >/dev/null 2>&1; then "
                "run nvidia_gpus nvidia-smi --query-gpu=index,name,uuid,memory.total,"
                "memory.used,utilization.gpu,temperature.gpu --format=csv,noheader,nounits; fi;"
            )
        return script
    if operation == "network":
        root = (
            shlex.quote(f"/sys/class/net/{selector}")
            if selector
            else "/sys/class/net/*"
        )
        return (
            prefix
            + f'c=0; for d in {root}; do [ -d "$d" ] || continue; '
            + 'c=$((c + 1)); [ "$c" -le 256 ] || break; '
            + "for n in address operstate carrier mtu speed duplex ifindex; do "
            + 'emit "$d/$n"; done; '
            + "for n in rx_bytes rx_packets rx_errors rx_dropped tx_bytes "
            + 'tx_packets tx_errors tx_dropped; do emit "$d/statistics/$n"; done; '
            + "done;"
        )
    if operation == "link":
        interface = shlex.quote(selector)
        return (
            prefix
            + f"run ip_link ip -details -statistics link show dev {interface}; "
            + f"run ethtool ethtool {interface}; "
            + f"run ethtool_stats ethtool -S {interface};"
        )
    if operation == "log_anomalies":
        options = _parse_log_selector(selector)
        since = shlex.quote(f"-{options['since_minutes']} minutes")
        # P0.2: the previous gate probed journalctl liveness over a fixed,
        # unrelated 5-minute window, then committed to either the journal
        # path or the log-file fallback before the real, user-requested
        # query ever ran. A quiet host (nothing logged in the last 5
        # minutes) could fail that probe and fall back even though
        # journalctl held the exact event the request asked about further
        # back; conversely, a host with unrelated recent chatter could
        # pass the probe and then return nothing for the real window
        # (clock drift, log rotation, an empty facility) with no fallback
        # ever attempted -- source_mode still reported "journalctl" for a
        # request that silently found nothing. Capture the real queries'
        # output first; fall back only when they are genuinely empty, or
        # journalctl is not present at all.
        journal = (
            "__nerdush_need_fallback=1; "
            "if command -v journalctl >/dev/null 2>&1; then "
            "__j1=$(journalctl --no-pager --reverse --lines=1000 "
            f"--since {since} --output=short-iso-precise --priority=0..4 2>&1); "
            "__j2=$(journalctl --no-pager --reverse --lines=1000 "
            f"--since {since} --output=short-iso-precise --dmesg 2>&1); "
            "__j3=$(journalctl --no-pager --reverse --lines=1500 "
            f"--since {since} --output=short-iso-precise 2>&1); "
            "printf '@@NERDUSH_COMMAND:journal_priority@@\\n'; "
            f"printf '%s' \"$__j1\" | head -c {limit}; printf '\\n'; "
            "printf '@@NERDUSH_COMMAND:journal_kernel@@\\n'; "
            f"printf '%s' \"$__j2\" | head -c {limit}; printf '\\n'; "
            "printf '@@NERDUSH_COMMAND:journal_all@@\\n'; "
            f"printf '%s' \"$__j3\" | head -c {limit}; printf '\\n'; "
            'if [ -n "$__j1$__j2$__j3" ]; then __nerdush_need_fallback=0; fi; '
            "fi; "
        )
        fallback = (
            'if [ "$__nerdush_need_fallback" = 1 ]; then '
            "printf '@@NERDUSH_COMMAND:fallback_logfiles@@\\n'; "
            "for p in /var/log/syslog /var/log/messages /var/adm/messages "
            "/var/log/kern.log /var/log/auth.log /var/log/daemon.log; do "
            '[ -r "$p" ] || continue; printf \'==> %s <==\\n\' "$p"; '
            'tail -n 1000 "$p"; done 2>&1 | tail -n 4000 '
            f"| head -c {limit}; printf '\\n'; "
            "printf '@@NERDUSH_COMMAND:fallback_dmesg@@\\n'; "
            f"dmesg 2>&1 | tail -n 2000 | head -c {limit}; printf '\\n'; fi;"
        )
        return prefix + journal + fallback
    if operation == "zfs":
        return prefix + _zfs_probe_script(
            selector,
            max_dataset_records=zfs_max_dataset_records,
            max_snapshot_records=zfs_max_snapshot_records,
            max_property_datasets=zfs_max_property_datasets,
        )
    commands: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
        "network_stack": (
            ("addresses", ("ip", "-details", "address", "show")),
            ("routes", ("ip", "route", "show", "table", "all")),
            ("neighbors", ("ip", "neighbor", "show")),
            ("bridge_links", ("bridge", "-details", "link", "show")),
            ("bridge_vlans", ("bridge", "vlan", "show")),
        ),
        "sockets": (
            ("socket_summary", ("ss", "-H", "-s")),
            ("listening_sockets", ("ss", "-H", "-lntup")),
        ),
        "firewall": (
            ("nft_ruleset", ("nft", "list", "ruleset")),
            ("iptables", ("iptables-save",)),
            ("ip6tables", ("ip6tables-save",)),
        ),
        "conntrack": (("conntrack_stats", ("conntrack", "-S")),),
        "services": (
            ("failed_units", ("systemctl", "--failed", "--no-pager", "--plain")),
            (
                "checkmk_units",
                (
                    "systemctl",
                    "status",
                    "check-mk-agent.socket",
                    "check-mk-agent-async.service",
                    "--no-pager",
                    "--plain",
                ),
            ),
        ),
        "timers": (("timers", ("systemctl", "list-timers", "--all", "--no-pager")),),
        "virtualization": (
            ("virt", ("systemd-detect-virt",)),
            ("bridge_links", ("bridge", "-details", "link", "show")),
            ("bridge_vlans", ("bridge", "vlan", "show")),
        ),
        "lldp": (("lldp_neighbors", ("lldpcli", "show", "neighbors", "-f", "json")),),
        "checkmk_agent": (
            (
                "checkmk_units",
                (
                    "systemctl",
                    "status",
                    "check-mk-agent.socket",
                    "check-mk-agent-async.service",
                    "--no-pager",
                    "--plain",
                ),
            ),
            ("checkmk_socket", ("ss", "-H", "-lnt", "sport", "=", ":6556")),
        ),
    }
    if operation in commands:
        script = prefix
        if operation == "conntrack":
            script += "emit /proc/sys/net/netfilter/nf_conntrack_count; emit /proc/sys/net/netfilter/nf_conntrack_max; "
        if operation == "virtualization":
            script += (
                'c=0; for p in /proc/net/bonding/*; do [ -f "$p" ] || continue; '
                'c=$((c + 1)); [ "$c" -le 32 ] || break; emit "$p"; done; '
            )
        for name, argv in commands[operation]:
            script += (
                "run "
                + shlex.quote(name)
                + " "
                + " ".join(shlex.quote(value) for value in argv)
                + "; "
            )
        return script
    root = shlex.quote(f"/sys/block/{selector}") if selector else "/sys/block/*"
    return (
        prefix
        + f'c=0; for d in {root}; do [ -d "$d" ] || continue; '
        + 'c=$((c + 1)); [ "$c" -le 128 ] || break; '
        + 'for n in size ro removable dev stat; do emit "$d/$n"; done; '
        + "for n in rotational logical_block_size physical_block_size nr_requests; "
        + 'do emit "$d/queue/$n"; done; '
        + 'for n in model serial vendor state; do emit "$d/device/$n"; done; '
        + "done; emit /proc/mounts;"
    )


def execute_linux_probe(
    target: LinuxTarget,
    probe: LinuxProbe,
    *,
    settings: TopologySettings,
) -> str:
    """Execute one internally built fixed probe through direct OpenSSH."""
    result = execute_ssh_command(target, probe.command, settings=settings)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "OpenSSH failed").strip()[:500]
        raise RuntimeError(detail)
    if not result.stdout:
        raise RuntimeError("Linux probe returned no data")
    return result.stdout


# Parse probe output.
def parse_probe_output(stdout: str) -> dict[str, str | None]:
    files: dict[str, str | None] = {}
    current = ""
    content: list[str] = []

    # Produce flush for discovery observations.
    def flush() -> None:
        if not current:
            return
        value = "\n".join(content).strip()
        files[current] = None if value == _UNAVAILABLE else value

    for line in str(stdout).replace("\r\n", "\n").split("\n"):
        marker = _FILE_MARKER_RE.fullmatch(line.strip())
        command_marker = _COMMAND_MARKER_RE.fullmatch(line.strip())
        if marker or command_marker:
            flush()
            current = (
                marker.group(1) if marker else f"command:{command_marker.group(1)}"
            )
            content = []
        elif current:
            content.append(line)
    flush()
    return files


# Produce normalise probe data for discovery observations.
def normalise_probe_data(
    operation: str,
    files: dict[str, str | None],
    *,
    selector: str = "",
    zfs_max_dataset_records: int = 100,
    zfs_max_snapshot_records: int = 200,
    zfs_max_property_datasets: int = 50,
) -> dict[str, Any]:
    available = {key: value for key, value in files.items() if value is not None}
    missing = sorted(key for key, value in files.items() if value is None)
    if operation == "system":
        load = _words(available.get("/proc/loadavg"))
        uptime = _words(available.get("/proc/uptime"))
        data: dict[str, Any] = {
            "hostname": available.get("/proc/sys/kernel/hostname"),
            "kernel_release": available.get("/proc/sys/kernel/osrelease"),
            "kernel_version": available.get("/proc/version"),
            "boot_id": available.get("/proc/sys/kernel/random/boot_id"),
            "uptime_seconds": _number(uptime[0]) if uptime else None,
            "load_average": {
                "1m": _number(load[0]) if len(load) > 0 else None,
                "5m": _number(load[1]) if len(load) > 1 else None,
                "15m": _number(load[2]) if len(load) > 2 else None,
            },
            "pid1_cgroup": _lines(available.get("/proc/1/cgroup"), 64),
        }
    elif operation == "hardware":
        cpuinfo = available.get("/proc/cpuinfo", "") or ""
        gpus: list[dict[str, Any]] = []
        for line in str(available.get("command:nvidia_gpus") or "").splitlines()[:64]:
            values = [item.strip() for item in line.split(",")]
            if len(values) != 7:
                continue
            gpus.append(
                {
                    "index": _integer(values[0]),
                    "name": values[1],
                    "uuid": values[2],
                    "memory_total_mib": _integer(values[3]),
                    "memory_used_mib": _integer(values[4]),
                    "utilization_percent": _number(values[5]),
                    "temperature_celsius": _number(values[6]),
                    "source": "nvidia-smi",
                }
            )
        if not gpus:
            for line in str(available.get("command:pci_devices") or "").splitlines()[
                :256
            ]:
                if re.search(r"(?:VGA|3D|Display) controller", line, re.IGNORECASE):
                    gpus.append({"description": line[:500], "source": "lspci"})
        data = {
            "dmi": {
                Path(path).name: value
                for path, value in available.items()
                if path.startswith("/sys/class/dmi/id/")
            },
            "logical_cpu_count": sum(
                1 for line in cpuinfo.splitlines() if line.startswith("processor")
            ),
            "cpu_model": _first_field(cpuinfo, ("model name", "Hardware", "Model")),
            "gpus": gpus,
            "gpu_count": len(gpus),
        }
    elif operation == "cpu":
        cpuinfo = available.get("/proc/cpuinfo", "") or ""
        stat = available.get("/proc/stat", "") or ""
        aggregate = next(
            (line.split() for line in stat.splitlines() if line.startswith("cpu ")),
            [],
        )
        names = (
            "user",
            "nice",
            "system",
            "idle",
            "iowait",
            "irq",
            "softirq",
            "steal",
            "guest",
            "guest_nice",
        )
        data = {
            "logical_cpu_count": sum(
                1 for line in cpuinfo.splitlines() if line.startswith("processor")
            ),
            "cpu_model": _first_field(cpuinfo, ("model name", "Hardware", "Model")),
            "aggregate_jiffies": {
                name: _integer(value)
                for name, value in zip(names, aggregate[1:], strict=False)
            },
            "interrupts_preview": _lines(available.get("/proc/interrupts"), 64),
            "softirqs_preview": _lines(available.get("/proc/softirqs"), 64),
        }
    elif operation == "memory":
        data = {
            "meminfo_bytes": _parse_units(available.get("/proc/meminfo")),
            "vmstat": _parse_integer_pairs(available.get("/proc/vmstat")),
        }
    elif operation == "pressure":
        data = {
            Path(path).name: _parse_pressure(value) for path, value in available.items()
        }
    elif operation == "network":
        interfaces: dict[str, dict[str, Any]] = {}
        pattern = re.compile(r"^/sys/class/net/([^/]+)/(.*)$")
        for path, value in available.items():
            match = pattern.match(path)
            if not match:
                continue
            interface, field = match.groups()
            key = field.replace("statistics/", "")
            interfaces.setdefault(interface, {})[key] = _scalar(value)
        data = {"interfaces": interfaces}
    elif operation == "storage":
        devices: dict[str, dict[str, Any]] = {}
        pattern = re.compile(r"^/sys/block/([^/]+)/(.*)$")
        for path, value in available.items():
            match = pattern.match(path)
            if not match:
                continue
            device, field = match.groups()
            key = field.replace("queue/", "").replace("device/", "")
            devices.setdefault(device, {})[key] = (
                _parse_integer_list(value) if key == "stat" else _scalar(value)
            )
        for values in devices.values():
            sectors = values.get("size")
            if isinstance(sectors, int):
                values["size_bytes"] = sectors * 512
        data = {
            "devices": devices,
            "mounts": _parse_mounts(available.get("/proc/mounts")),
        }
    elif operation == "cgroups":
        data = {
            "membership": {
                path: _lines(value, 128)
                for path, value in available.items()
                if path.startswith("/proc/")
            },
            "limits": {
                Path(path).name: _scalar(value)
                for path, value in available.items()
                if path.startswith("/sys/fs/cgroup/")
            },
        }
    elif operation == "log_anomalies":
        data = _normalise_log_anomalies(available, selector)
    elif operation == "zfs":
        data = _normalise_zfs(
            available,
            selector,
            max_dataset_records=zfs_max_dataset_records,
            max_snapshot_records=zfs_max_snapshot_records,
            max_property_datasets=zfs_max_property_datasets,
        )
    else:
        data = {
            "sections": {
                path.removeprefix("command:"): _lines(value, 512)
                if path.startswith("command:")
                else _lines(value, 256)
                for path, value in available.items()
            }
        }
    if missing:
        data["unavailable"] = missing
    return data


_LOG_VOLATILE_RE = re.compile(
    r"(?:[0-9a-f]{8}(?:[-_][0-9a-f]{4}){3}[-_][0-9a-f]{12}"  # uuids, any separator
    r"|[0-9a-f]{12,}"  # container and image digests
    r"|\d{1,3}(?:\.\d{1,3}){3}"  # addresses
    r"|\[\d+\]"  # pids in brackets
    r"|\d+)",  # any remaining number
    re.IGNORECASE,
)


def _log_dedup_key(line: str) -> str:
    """Collapse one log line to what stays constant across repetitions.

    A busy host repeats the same defect with a fresh timestamp, pid and
    container id every time. Keying on the raw line therefore never folds them,
    and a hundred copies of one message crowd out everything else.
    """
    body = _LOG_TIMESTAMP_RE.sub("", line, count=1) if _LOG_TIMESTAMP_RE else line
    body = _LOG_VOLATILE_RE.sub("#", body)
    return " ".join(body.split()).casefold()


# Parse log selector.
def _parse_log_selector(selector: str) -> dict[str, Any]:
    options: Any = {}
    if str(selector).strip():
        try:
            options = json.loads(selector)
        except (TypeError, ValueError) as exc:
            raise ValueError("log selector must be valid JSON") from exc
    if not isinstance(options, dict):
        raise TypeError("log selector must be a JSON object")
    since_minutes = options.get("since_minutes", 360)
    max_events = options.get("max_events", 50)
    query = str(options.get("query", "")).strip()
    custom_regex = str(options.get("regex", "")).strip()
    include_all = bool(options.get("include_all", False))
    if isinstance(since_minutes, bool) or not isinstance(since_minutes, int):
        raise TypeError("since_minutes must be an integer")
    if not 1 <= since_minutes <= 10_080:
        raise ValueError("since_minutes must be between 1 and 10080")
    if isinstance(max_events, bool) or not isinstance(max_events, int):
        raise TypeError("max_events must be an integer")
    if not 1 <= max_events <= 100:
        raise ValueError("max_events must be between 1 and 100")
    if len(query) > _LOG_SELECTOR_MAX_QUERY or any(
        character in query for character in "\r\n\x00"
    ):
        raise ValueError("log query must be one bounded text fragment")
    if len(custom_regex) > _LOG_SELECTOR_MAX_REGEX or any(
        character in custom_regex for character in "\r\n\x00"
    ):
        raise ValueError("log regex must be one bounded expression")
    return {
        "since_minutes": since_minutes,
        "query": query,
        "regex": custom_regex,
        "max_events": max_events,
        "include_all": include_all,
    }


# Produce normalise log anomalies for discovery observations.
def _normalise_log_anomalies(
    available: dict[str, str], selector: str
) -> dict[str, Any]:
    options = _parse_log_selector(selector)
    query = str(options["query"]).casefold()
    custom_regex_text = str(options["regex"])
    max_events = int(options["max_events"])
    events: list[dict[str, Any]] = []
    collection_warnings: list[str] = []
    seen: set[str] = set()
    repeats: Counter[str] = Counter()
    by_key: dict[str, dict[str, Any]] = {}
    scanned_lines = 0
    regex_matched_lines = 0
    regex_error: str | None = None
    custom_pattern: timeout_regex.Pattern | None = None
    regex_started = time.perf_counter()
    if custom_regex_text:
        try:
            custom_pattern = timeout_regex.compile(
                custom_regex_text,
                timeout_regex.IGNORECASE,
            )
        except timeout_regex.error as exc:
            regex_error = f"invalid_regex: {str(exc)[:300]}"
    collection_error = re.compile(
        r"^(?:-- No entries --|No journal files were found|"
        r"dmesg: read kernel buffer failed|journalctl: unrecognized option)",
        re.IGNORECASE,
    )

    for path, content in available.items():
        source = path.removeprefix("command:")
        lines = str(content).splitlines()
        if source.startswith("fallback_"):
            lines.reverse()
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("==> "):
                continue
            scanned_lines += 1
            if collection_error.search(line):
                if line not in collection_warnings:
                    collection_warnings.append(line[:500])
                continue
            custom_matched = False
            if custom_pattern is not None:
                if (
                    time.perf_counter() - regex_started
                    > _LOG_REGEX_TOTAL_TIMEOUT_SECONDS
                ):
                    regex_error = "regex_total_timeout"
                    custom_pattern = None
                else:
                    try:
                        custom_matched = bool(
                            custom_pattern.search(
                                line,
                                timeout=_LOG_REGEX_LINE_TIMEOUT_SECONDS,
                            )
                        )
                    except TimeoutError:
                        regex_error = "regex_line_timeout"
                        custom_pattern = None
            matched = next(
                (
                    (signal, severity, category)
                    for signal, severity, category, pattern in _LOG_PATTERNS
                    if pattern.search(line)
                ),
                None,
            )
            if matched is None:
                if custom_matched:
                    matched = ("llm_regex_match", "warning", "custom")
                elif options["include_all"]:
                    matched = ("log_event", "info", "system")
                elif source != "journal_priority":
                    continue
                else:
                    matched = ("journal_priority", "warning", "system")
            signal, severity, category = matched
            timestamp_match = _LOG_TIMESTAMP_RE.match(line)
            timestamp = timestamp_match.group("timestamp") if timestamp_match else None
            deduplication_key = _log_dedup_key(line)
            if deduplication_key in seen:
                repeats[deduplication_key] += 1
                continue
            seen.add(deduplication_key)
            if custom_matched:
                regex_matched_lines += 1
            event = {
                "timestamp": timestamp,
                "severity": severity,
                "category": category,
                "signal": signal,
                "source": source,
                "message": line[:1000],
            }
            if (
                query
                and query
                not in " ".join(
                    str(value) for value in event.values() if value is not None
                ).casefold()
            ):
                continue
            events.append(event)
            by_key[deduplication_key] = event

    for key, extra in repeats.items():
        if event := by_key.get(key):
            event["occurrences"] = extra + 1

    events.sort(key=lambda item: str(item.get("timestamp") or ""), reverse=True)
    severity_counts = Counter(str(item["severity"]) for item in events)
    category_counts = Counter(str(item["category"]) for item in events)
    signal_counts = Counter(str(item["signal"]) for item in events)
    returned = events[:max_events]
    journal_used = any(key.startswith("command:journal_") for key in available)
    return {
        "source_mode": "journalctl" if journal_used else "log_files_and_dmesg",
        "journalctl_preferred": True,
        "requested_window_minutes": options["since_minutes"],
        "include_all": options["include_all"],
        "time_filter_exact": journal_used,
        "query": options["query"] or None,
        "regex_used": custom_regex_text or None,
        "regex_evaluated_locally": bool(custom_regex_text),
        "regex_matched_lines": regex_matched_lines,
        "regex_error": regex_error,
        "regex_limits": {
            "max_pattern_chars": _LOG_SELECTOR_MAX_REGEX,
            "line_timeout_ms": round(_LOG_REGEX_LINE_TIMEOUT_SECONDS * 1000),
            "total_timeout_ms": round(_LOG_REGEX_TOTAL_TIMEOUT_SECONDS * 1000),
        },
        "scanned_lines": scanned_lines,
        "matched_events": len(events),
        "returned_events": len(returned),
        "truncated": len(events) > len(returned),
        "counts": {
            "severity": dict(severity_counts),
            "category": dict(category_counts),
            "signal": dict(signal_counts),
        },
        "events": returned,
        "collection_warnings": collection_warnings,
    }


_ZFS_POOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_ZFS_VIEWS = frozenset(
    {"summary", "datasets", "properties", "pool_properties", "snapshots", "performance"}
)
_ZFS_PROPERTY_NAMES = (
    "compression,recordsize,atime,relatime,checksum,sync,dedup,copies,"
    "primarycache,secondarycache,quota,refquota,reservation,refreservation,"
    "readonly,canmount,mountpoint,snapdir,encryption,keystatus"
)
_ZFS_POOL_PROPERTY_NAMES = (
    "autoexpand,autoreplace,ashift,autotrim,bootfs,cachefile,comment,"
    "compatibility,delegation,failmode,listsnapshots,multihost,readonly"
)


# Parse zfs selector.
def _parse_zfs_selector(
    selector: str,
    *,
    max_dataset_records: int = 100,
    max_snapshot_records: int = 200,
    max_property_datasets: int = 50,
) -> dict[str, Any]:
    raw = str(selector).strip()
    if not raw:
        return {"view": "summary", "pool": "", "offset": 0, "limit": 0}
    try:
        options = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("zfs selector must be a JSON object") from exc
    if not isinstance(options, dict):
        raise TypeError("zfs selector must be a JSON object")
    view = str(options.get("view", "summary")).strip().lower()
    if view not in _ZFS_VIEWS:
        raise ValueError(
            "zfs selector view must be summary, datasets, properties, pool_properties, snapshots or performance"
        )
    pool = str(options.get("pool", "")).strip()
    if pool and not _ZFS_POOL_RE.fullmatch(pool):
        raise ValueError("zfs selector pool must be one exact pool name")
    offset = options.get("offset", 0)
    limit = options.get("limit", 0)
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 10_000:
        raise ValueError("zfs selector offset must be an integer between 0 and 10000")
    maximum = {
        "datasets": max_dataset_records,
        "snapshots": max_snapshot_records,
        "properties": max_property_datasets,
        "pool_properties": max_property_datasets,
    }.get(view, 0)
    if limit in (None, 0):
        limit = maximum
    if maximum and (
        isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum
    ):
        raise ValueError(f"zfs selector limit must be an integer between 1 and {maximum}")
    if not maximum:
        limit = 0
        if offset:
            raise ValueError("zfs selector offset is only supported for datasets, properties and snapshots")
    return {"view": view, "pool": pool, "offset": offset, "limit": limit}


# Produce zfs probe script for discovery observations.
def _zfs_probe_script(
    selector: str,
    *,
    max_dataset_records: int,
    max_snapshot_records: int,
    max_property_datasets: int,
) -> str:
    options = _parse_zfs_selector(
        selector,
        max_dataset_records=max_dataset_records,
        max_snapshot_records=max_snapshot_records,
        max_property_datasets=max_property_datasets,
    )
    view = str(options["view"])
    pool = str(options["pool"])
    pool_arg = f" {shlex.quote(pool)}" if pool else ""
    recursive_arg = f" -r{pool_arg}" if pool else ""
    properties_recursive_arg = recursive_arg
    offset = int(options["offset"])
    limit = int(options["limit"])
    page = (
        f"awk 'NR > {offset} && NR <= {offset + limit}'"
        if limit
        else "cat"
    )
    property_page = (
        "awk -F '\\t' '($1 != last) { last=$1; groups++ } "
        + f"groups > {offset} && groups <= {offset + limit}'"
        if limit
        else "cat"
    )
    unavailable = (
        "if ! command -v zfs >/dev/null 2>&1 || ! command -v zpool >/dev/null 2>&1; "
        "then printf '@@NERDUSH_COMMAND:zfs_unavailable@@\\n'; "
        "printf 'zfs_or_zpool_not_installed\\n'; "
    )
    if view == "summary":
        body = (
            "run zfs_version zfs version; "
            "run zpool_version zpool version; "
            "run pools zpool list -H -p -o name,size,alloc,free,cap,health,fragmentation,dedupratio; "
            f"run pool_status zpool status -P{pool_arg}; "
        )
    elif view == "datasets":
        body = (
            "printf '@@NERDUSH_COMMAND:datasets@@\\n'; "
            "zfs list -H -p -o name,type,used,avail,refer,logicalused,usedbysnapshots,mountpoint"
            f"{recursive_arg} 2>&1 | {page}; printf '\\n'; "
        )
    elif view == "properties":
        body = (
            "printf '@@NERDUSH_COMMAND:properties@@\\n'; "
            "zfs get -H -p -o name,property,value,source"
            f"{properties_recursive_arg} -t filesystem,volume {_ZFS_PROPERTY_NAMES}{pool_arg} 2>&1 | {property_page}; printf '\\n'; "
        )
    elif view == "pool_properties":
        body = (
            "printf '@@NERDUSH_COMMAND:pool_properties@@\\n'; "
            "zpool get -H -p -o name,property,value,source "
            f"{_ZFS_POOL_PROPERTY_NAMES}{pool_arg} 2>&1 | {property_page}; printf '\\n'; "
        )
    elif view == "snapshots":
        body = (
            "printf '@@NERDUSH_COMMAND:snapshots@@\\n'; "
            "zfs list -H -p -t snapshot -o name,used,refer,creation"
            f"{recursive_arg} 2>&1 | {page}; printf '\\n'; "
        )
    else:
        body = (
            f"run zpool_iostat zpool iostat -H -p -v{pool_arg} 1 2; "
            "emit /proc/spl/kstat/zfs/arcstats; "
        )
    return unavailable + "else " + body + "fi;"


# Produce zfs rows for discovery observations.
def _zfs_rows(value: str | None, columns: tuple[str, ...]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in str(value or "").splitlines():
        parts = line.split("\t")
        if len(parts) != len(columns):
            continue
        rows.append({key: _scalar(item) for key, item in zip(columns, parts, strict=True)})
    return rows


# Produce normalise zfs for discovery observations.
def _normalise_zfs(
    available: dict[str, str],
    selector: str,
    *,
    max_dataset_records: int = 100,
    max_snapshot_records: int = 200,
    max_property_datasets: int = 50,
) -> dict[str, Any]:
    options = _parse_zfs_selector(
        selector,
        max_dataset_records=max_dataset_records,
        max_snapshot_records=max_snapshot_records,
        max_property_datasets=max_property_datasets,
    )
    view = str(options["view"])
    result: dict[str, Any] = {
        "installed": "command:zfs_unavailable" not in available,
        "view": view,
        "pool": options["pool"] or None,
        "offset": options["offset"],
        "limit": options["limit"] or None,
        "source": "openssh-fixed-readonly",
    }
    if not result["installed"]:
        result["unavailable_reason"] = "zfs_or_zpool_not_installed"
        return result
    if view == "summary":
        result.update(
            {
                "zfs_version": _lines(available.get("command:zfs_version"), 32),
                "zpool_version": _lines(available.get("command:zpool_version"), 32),
                "pools": _zfs_rows(
                    available.get("command:pools"),
                    (
                        "name", "size_bytes", "allocated_bytes", "free_bytes", "capacity",
                        "health", "fragmentation", "dedup_ratio",
                    ),
                ),
                "pool_status": _lines(available.get("command:pool_status"), 512),
            }
        )
    elif view == "datasets":
        rows = _zfs_rows(
            available.get("command:datasets"),
            (
                "name", "type", "used_bytes", "available_bytes", "referenced_bytes",
                "logical_used_bytes", "used_by_snapshots_bytes", "mountpoint",
            ),
        )
        result.update({"datasets": rows, "returned_records": len(rows)})
    elif view == "properties":
        properties: dict[str, dict[str, dict[str, Any]]] = {}
        for row in _zfs_rows(
            available.get("command:properties"),
            ("dataset", "property", "value", "source"),
        ):
            dataset = str(row.pop("dataset"))
            name = str(row.pop("property"))
            properties.setdefault(dataset, {})[name] = row
        result.update(
            {
                "datasets": properties,
                "returned_datasets": len(properties),
                "property_names": _ZFS_PROPERTY_NAMES.split(","),
            }
        )
    elif view == "pool_properties":
        properties: dict[str, dict[str, dict[str, Any]]] = {}
        for row in _zfs_rows(
            available.get("command:pool_properties"),
            ("pool", "property", "value", "source"),
        ):
            pool = str(row.pop("pool"))
            name = str(row.pop("property"))
            properties.setdefault(pool, {})[name] = row
        result.update(
            {
                "pools": properties,
                "returned_pools": len(properties),
                "property_names": _ZFS_POOL_PROPERTY_NAMES.split(","),
            }
        )
    elif view == "snapshots":
        rows = _zfs_rows(
            available.get("command:snapshots"),
            ("name", "used_bytes", "referenced_bytes", "created_at"),
        )
        result.update({"snapshots": rows, "returned_records": len(rows)})
    else:
        result.update(
            {
                "zpool_iostat": _lines(available.get("command:zpool_iostat"), 512),
                "arcstats": _parse_integer_pairs(
                    available.get("/proc/spl/kstat/zfs/arcstats")
                ),
            }
        )
    return result


# Produce words for discovery observations.
def _words(value: str | None) -> list[str]:
    return str(value or "").split()


# Produce lines for discovery observations.
def _lines(value: str | None, limit: int) -> list[str]:
    return str(value or "").splitlines()[:limit]


# Produce number for discovery observations.
def _number(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# Produce integer for discovery observations.
def _integer(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# Produce scalar for discovery observations.
def _scalar(value: str | None) -> str | int | float | None:
    selected = str(value or "").strip()
    integer = _integer(selected)
    if integer is not None:
        return integer
    number = _number(selected)
    return number if number is not None else selected or None


# Produce first field for discovery observations.
def _first_field(content: str, names: tuple[str, ...]) -> str | None:
    for line in content.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key.strip() in names:
            return value.strip() or None
    return None


# Parse units.
def _parse_units(value: str | None) -> dict[str, int | str]:
    result: dict[str, int | str] = {}
    for line in str(value or "").splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        parts = raw.split()
        if not parts:
            continue
        number = _integer(parts[0])
        if number is not None and len(parts) > 1 and parts[1].lower() == "kb":
            result[key.strip()] = number * 1024
        else:
            result[key.strip()] = number if number is not None else raw.strip()
    return result


# Parse integer pairs.
def _parse_integer_pairs(value: str | None) -> dict[str, int]:
    result: dict[str, int] = {}
    for line in str(value or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and _integer(parts[1]) is not None:
            result[parts[0]] = int(parts[1])
    return result


# Parse integer list.
def _parse_integer_list(value: str | None) -> list[int]:
    return [number for item in _words(value) if (number := _integer(item)) is not None]


# Parse mounts.
def _parse_mounts(value: str | None) -> list[dict[str, str | list[str]]]:
    result: list[dict[str, str | list[str]]] = []
    secret_option = re.compile(
        r"^(?:password|passwd|credentials|secret|token|key)=", re.IGNORECASE
    )
    for line in str(value or "").splitlines()[:256]:
        parts = line.split()
        if len(parts) < 4:
            continue
        options = [
            "<redacted>" if secret_option.match(item) else item
            for item in parts[3].split(",")
        ]
        result.append(
            {
                "source": parts[0],
                "target": parts[1],
                "filesystem": parts[2],
                "options": options,
            }
        )
    return result


# Parse pressure.
def _parse_pressure(value: str) -> dict[str, dict[str, float]]:
    result: dict[str, dict[str, float]] = {}
    for line in str(value).splitlines():
        parts = line.split()
        if not parts:
            continue
        metrics: dict[str, float] = {}
        for item in parts[1:]:
            if "=" not in item:
                continue
            key, raw = item.split("=", 1)
            number = _number(raw)
            if number is not None:
                metrics[key] = number
        result[parts[0]] = metrics
    return result
