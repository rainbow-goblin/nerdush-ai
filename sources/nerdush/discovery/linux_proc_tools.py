from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import shlex
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nerdush.config import TopologySettings
from nerdush.discovery.linux_openssh import (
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
    }
)
STABLE_OPERATIONS = frozenset({"hardware"})
_INTERFACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}$")
_DEVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_FILE_MARKER_RE = re.compile(r"^@@NERDUSH_FILE:(/.+)@@$")
_COMMAND_MARKER_RE = re.compile(r"^@@NERDUSH_COMMAND:([a-z0-9_-]+)@@$")
_UNAVAILABLE = "@@NERDUSH_UNAVAILABLE@@"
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


class LinuxProcService:
    """Cached and rate-limited fixed Linux diagnostics over direct OpenSSH."""

    def __init__(self, redis_client: Any, settings: TopologySettings) -> None:
        self.redis = redis_client
        self.settings = settings
        self.prefix = f"{settings.redis_prefix.rstrip(':')}:linux-proc-tools:v1"
        self._semaphore = asyncio.Semaphore(settings.linux_proc_tool_global_concurrency)

    async def query(
        self,
        host: str,
        operation: str,
        *,
        selector: str = "",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        selected_operation = str(operation).strip().lower()
        probe = build_linux_probe(
            selected_operation,
            selector=selector,
            max_file_bytes=self.settings.linux_proc_tool_max_file_bytes,
        )
        try:
            target = await asyncio.to_thread(
                resolve_linux_target,
                self.settings.runtime_inventory_path,
                host,
                settings=self.settings,
            )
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
            host_lock_acquired = bool(
                await self.redis.set(
                    host_lock,
                    token,
                    nx=True,
                    ex=self.settings.linux_proc_tool_lock_ttl_seconds,
                )
            )
            if not host_lock_acquired:
                return {
                    "error": "linux_host_busy",
                    "host": target.name,
                    "operation": selected_operation,
                }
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
            data = normalise_probe_data(selected_operation, files)
            data = _bound_data(
                data,
                max_chars=self.settings.linux_proc_tool_max_result_chars,
            )
            collected_epoch = time.time()
            result = {
                "host": target.name,
                "address": target.host,
                "source": "openssh-fixed-readonly",
                "operation": selected_operation,
                "selector": probe.selector or None,
                "collected_at": datetime.fromtimestamp(
                    collected_epoch, tz=timezone.utc
                ).isoformat(),
                "collected_epoch": collected_epoch,
                "cache_hit": False,
                "data": data,
            }
            ttl = (
                self.settings.linux_proc_tool_stable_cache_ttl_seconds
                if selected_operation in STABLE_OPERATIONS
                else self.settings.linux_proc_tool_cache_ttl_seconds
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


def target_from_inventory(path: str | Path, host: str) -> LinuxTarget | None:
    needle = str(host).strip().lower()
    matches = [
        target
        for target in inventory_linux_targets(path)
        if needle in {target.name.lower(), target.host.lower()}
    ]
    return matches[0] if len(matches) == 1 else None


def build_linux_probe(
    operation: str,
    *,
    selector: str = "",
    max_file_bytes: int = 32_768,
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
    elif selected:
        raise ValueError(f"{selected_operation} does not accept a selector")

    command = _probe_script(
        selected_operation,
        selected,
        max_file_bytes=max_file_bytes,
    )
    return LinuxProbe(selected_operation, selected, command)


def _probe_script(operation: str, selector: str, *, max_file_bytes: int) -> str:
    limit = max(1024, min(int(max_file_bytes), 262_144))
    prefix = (
        "LC_ALL=C; export LC_ALL; "
        'emit(){ p="$1"; printf \'@@NERDUSH_FILE:%s@@\\n\' "$p"; '
        f'if [ -r "$p" ]; then head -c {limit} "$p"; printf \'\\n\'; '
        f"else printf '{_UNAVAILABLE}\\n'; fi; }}; "
        'run(){ n="$1"; shift; printf \'@@NERDUSH_COMMAND:%s@@\\n\' "$n"; '
        f"\"$@\" 2>&1 | head -c {limit}; printf '\\n'; }}; "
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
        return prefix + " ".join(
            f"emit {shlex.quote(path)};" for path in constants[operation]
        )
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


def parse_probe_output(stdout: str) -> dict[str, str | None]:
    files: dict[str, str | None] = {}
    current = ""
    content: list[str] = []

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


def normalise_probe_data(
    operation: str,
    files: dict[str, str | None],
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


def _words(value: str | None) -> list[str]:
    return str(value or "").split()


def _lines(value: str | None, limit: int) -> list[str]:
    return str(value or "").splitlines()[:limit]


def _number(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _integer(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _scalar(value: str | None) -> str | int | float | None:
    selected = str(value or "").strip()
    integer = _integer(selected)
    if integer is not None:
        return integer
    number = _number(selected)
    return number if number is not None else selected or None


def _first_field(content: str, names: tuple[str, ...]) -> str | None:
    for line in content.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key.strip() in names:
            return value.strip() or None
    return None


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


def _parse_integer_pairs(value: str | None) -> dict[str, int]:
    result: dict[str, int] = {}
    for line in str(value or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and _integer(parts[1]) is not None:
            result[parts[0]] = int(parts[1])
    return result


def _parse_integer_list(value: str | None) -> list[int]:
    return [number for item in _words(value) if (number := _integer(item)) is not None]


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


def _bound_data(value: Any, *, max_chars: int) -> Any:
    encoded = json.dumps(value, ensure_ascii=False, default=str)
    if len(encoded) <= max_chars:
        return value
    return {
        "truncated": True,
        "original_chars": len(encoded),
        "preview": encoded[:max_chars],
    }
