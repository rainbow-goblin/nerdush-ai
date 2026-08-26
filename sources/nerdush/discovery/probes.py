from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger(__name__)

SECTION_RE = re.compile(r"^<<<([^>]+)>>>")
AGENT_OS_RE = re.compile(r"^(?:AgentOS|OS)\s*:\s*(.+)$", re.IGNORECASE)


def _ip(value: Any) -> str | None:
    try:
        address = ipaddress.ip_address(str(value).strip())
    except ValueError:
        return None
    return str(address) if not address.is_unspecified else None


def probe_targets_from_graph(graph: Mapping[str, Any]) -> dict[str, str]:
    """Return real Check_MK/nmap targets, excluding logical and baseline-only hosts."""
    targets: dict[str, str] = {}
    for node in graph.get("nodes", []):
        if node.get("type") != "host":
            continue
        sources = {str(item) for item in node.get("sources", [])}
        if not sources.intersection({"checkmk_livestatus", "nmap"}):
            continue
        attrs = node.get("attributes", {})
        if not isinstance(attrs, Mapping):
            continue
        address = _ip(attrs.get("address") or attrs.get("ansible_host"))
        if not address:
            continue
        name = str(node.get("name") or node.get("id") or address)
        targets[name] = address
    return targets


def parse_checkmk_agent_output(output: bytes, max_bytes: int) -> dict[str, Any]:
    sample = output[:max_bytes].decode("utf-8", errors="replace")
    sections: list[str] = []
    agent_os: str | None = None
    in_checkmk = False
    for line in sample.splitlines():
        section = SECTION_RE.match(line.strip())
        if section:
            name = section.group(1).strip()
            if name and name not in sections and len(sections) < 64:
                sections.append(name)
            in_checkmk = name.lower().split(":", 1)[0] == "check_mk"
            continue
        if in_checkmk and agent_os is None:
            match = AGENT_OS_RE.match(line.strip())
            if match:
                agent_os = match.group(1).strip().lower()[:64]
    return {
        "available": bool(sections),
        "bytes_received": len(output),
        "truncated": len(output) > max_bytes,
        "sections": sections,
        "agent_os": agent_os,
    }


async def _run_command(
    args: list[str], *, timeout_seconds: float
) -> tuple[int | None, bytes, bytes, str | None]:
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return None, b"", b"", "executable_not_found"
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=timeout_seconds
        )
    except TimeoutError:
        process.kill()
        await process.communicate()
        return None, b"", b"", "timeout"
    return process.returncode, stdout, stderr, None


async def _probe_snmp(
    address: str,
    *,
    binary: str,
    community: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    returncode, stdout, stderr, error = await _run_command(
        [
            binary,
            "-v2c",
            "-c",
            community,
            "-t",
            str(timeout_seconds),
            "-r",
            "0",
            "-Oqv",
            address,
            ".1.3.6.1.2.1.1.1.0",
            ".1.3.6.1.2.1.1.2.0",
        ],
        timeout_seconds=timeout_seconds + 1.0,
    )
    lines = [
        line.strip().strip('"')
        for line in stdout.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    result: dict[str, Any] = {
        "available": returncode == 0 and bool(lines),
        "version": "2c",
    }
    if result["available"]:
        result["sys_description"] = lines[0][:1000]
        result["sys_object_id"] = lines[1][:256] if len(lines) > 1 else None
    else:
        detail = error or stderr.decode("utf-8", errors="replace").strip()
        result["error"] = (detail or f"exit_{returncode}")[:200]
    return result


async def _probe_checkmk_agent(
    address: str,
    *,
    curl_binary: str,
    port: int,
    timeout_seconds: float,
    max_bytes: int,
) -> dict[str, Any]:
    host = f"[{address}]" if ":" in address else address
    returncode, stdout, stderr, error = await _run_command(
        [
            curl_binary,
            "--silent",
            "--show-error",
            "--connect-timeout",
            str(timeout_seconds),
            "--max-time",
            str(timeout_seconds),
            f"telnet://{host}:{int(port)}",
        ],
        timeout_seconds=timeout_seconds + 1.0,
    )
    result = parse_checkmk_agent_output(stdout, max_bytes)
    result["port"] = int(port)
    result["tcp_response"] = bool(stdout)
    if returncode != 0 or not result["available"]:
        detail = error or stderr.decode("utf-8", errors="replace").strip()
        result["error"] = (
            detail or ("invalid_agent_output" if stdout else f"exit_{returncode}")
        )[:200]
    return result


async def probe_graph_hosts(
    graph: Mapping[str, Any],
    *,
    concurrency: int,
    timeout_seconds: float,
    snmp_enabled: bool,
    snmp_binary: str,
    snmp_community: str,
    checkmk_agent_enabled: bool,
    curl_binary: str,
    checkmk_agent_port: int,
    checkmk_agent_max_bytes: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    targets = probe_targets_from_graph(graph)
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))

    async def probe_one(name: str, address: str) -> tuple[str, dict[str, Any]]:
        async with semaphore:
            result: dict[str, Any] = {"address": address}
            calls = []
            call_names = []
            if snmp_enabled:
                calls.append(
                    _probe_snmp(
                        address,
                        binary=snmp_binary,
                        community=snmp_community,
                        timeout_seconds=timeout_seconds,
                    )
                )
                call_names.append("snmp")
            if checkmk_agent_enabled:
                calls.append(
                    _probe_checkmk_agent(
                        address,
                        curl_binary=curl_binary,
                        port=checkmk_agent_port,
                        timeout_seconds=timeout_seconds,
                        max_bytes=checkmk_agent_max_bytes,
                    )
                )
                call_names.append("checkmk_agent")
            values = await asyncio.gather(*calls)
            result.update(dict(zip(call_names, values, strict=True)))
            return name, result

    rows = await asyncio.gather(
        *(probe_one(name, address) for name, address in targets.items())
    )
    results = dict(rows)
    snmp_ok = sum(
        1 for item in results.values() if item.get("snmp", {}).get("available")
    )
    agent_ok = sum(
        1
        for item in results.values()
        if item.get("checkmk_agent", {}).get("available")
    )
    linux_agents = sum(
        1
        for item in results.values()
        if str(item.get("checkmk_agent", {}).get("agent_os") or "").lower()
        == "linux"
    )
    logger.info(
        "DISCOVERY_SERVICE_PROBES targets=%d snmp_ok=%d checkmk_agent_ok=%d linux_agents=%d",
        len(targets),
        snmp_ok,
        agent_ok,
        linux_agents,
    )
    return results, {
        "state": "completed",
        "targets": len(targets),
        "snmp_ok": snmp_ok,
        "checkmk_agent_ok": agent_ok,
        "checkmk_linux_agents": linux_agents,
    }
