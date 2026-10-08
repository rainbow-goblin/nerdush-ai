from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    Udp6TransportTarget,
    UdpTransportTarget,
    get_cmd,
)

from .snmp_auth import SnmpAuthError, safe_snmp_error, select_snmp_auth

logger = logging.getLogger(__name__)

SECTION_RE = re.compile(r"^<<<([^>]+)>>>")
AGENT_OS_RE = re.compile(r"^(?:AgentOS|OS)\s*:\s*(.+)$", re.IGNORECASE)
SYS_DESCR_OID = "1.3.6.1.2.1.1.1.0"
SYS_OBJECT_ID_OID = "1.3.6.1.2.1.1.2.0"


# Produce ip for discovery observations.
def _ip(value: Any) -> str | None:
    try:
        address = ipaddress.ip_address(str(value).strip())
    except ValueError:
        return None
    return str(address) if not address.is_unspecified else None


def probe_targets_from_graph(graph: Mapping[str, Any]) -> dict[str, str]:
    """Return trusted machine targets, excluding raw scan-only observations.

    Active baseline inventory entries are operator-authorized targets even when
    Check_MK intentionally does not monitor them. Disabled baseline entries
    never enter the graph, and Nmap alone still cannot authorize a probe.
    """
    targets: dict[str, str] = {}
    for node in graph.get("nodes", []):
        if node.get("type") != "host":
            continue
        sources = {str(item) for item in node.get("sources", [])}
        if not sources.intersection(
            {"checkmk_livestatus", "ansible_inventory"}
        ):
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


# Parse checkmk agent output.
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


# Produce pretty for discovery observations.
def _pretty(value: Any) -> str:
    pretty_print = getattr(value, "prettyPrint", None)
    return str(pretty_print() if callable(pretty_print) else value)


async def probe_snmp_host(address: str, *, host: str, settings, engine: SnmpEngine,
                          timeout_seconds: float, retries: int = 0) -> dict[str, Any]:
    """Use the same exact-host credential selection as every SNMP collector."""
    try:
        auth = select_snmp_auth(settings, host)
    except SnmpAuthError:
        return {"available": False, "error": "snmp_auth_secret_unavailable"}
    return await _probe_snmp(address, engine=engine, community=auth.community,
                             version=auth.version, port=auth.port,
                             timeout_seconds=timeout_seconds, retries=retries)


# Probe snmp.
async def _probe_snmp(
    address: str,
    *,
    engine: SnmpEngine,
    community: str,
    version: str,
    port: int,
    timeout_seconds: float,
    retries: int = 0,
) -> dict[str, Any]:
    result: dict[str, Any] = {"available": False, "version": version, "port": port}
    try:
        target_class = (
            Udp6TransportTarget if ipaddress.ip_address(address).version == 6
            else UdpTransportTarget
        )
        target = await target_class.create(
            (address, int(port)), timeout=timeout_seconds, retries=retries
        )
        error_indication, error_status, error_index, var_binds = await asyncio.wait_for(
            get_cmd(
                engine,
                CommunityData(community, mpModel=0 if version == "1" else 1),
                target,
                ContextData(),
                ObjectType(ObjectIdentity(SYS_DESCR_OID)),
                ObjectType(ObjectIdentity(SYS_OBJECT_ID_OID)),
                lookupMib=False,
            ),
            timeout=timeout_seconds + 1.0,
        )
        if error_indication:
            result["error"] = safe_snmp_error(_pretty(error_indication), community)[:200]
            return result
        if error_status:
            detail = _pretty(error_status)
            if error_index:
                detail = f"{detail} at index {int(error_index)}"
            result["error"] = safe_snmp_error(detail, community)[:200]
            return result
        values = [_pretty(var_bind[1]) for var_bind in var_binds]
        if not values:
            result["error"] = "empty_response"
            return result
        result["available"] = True
        result["sys_description"] = values[0][:1000]
        result["sys_object_id"] = values[1][:256] if len(values) > 1 else None
        return result
    except TimeoutError:
        result["error"] = "timeout"
        return result
    except Exception as exc:  # noqa: BLE001 - isolate one bounded probe failure
        result["error"] = safe_snmp_error(f"{type(exc).__name__}: {exc}", community)[:200]
        return result


# Probe checkmk agent.
async def _probe_checkmk_agent(
    address: str,
    *,
    port: int,
    timeout_seconds: float,
    max_bytes: int,
) -> dict[str, Any]:
    output = bytearray()
    connected = False

    # Produce exchange for discovery observations.
    async def exchange() -> None:
        nonlocal connected
        reader, writer = await asyncio.open_connection(address, int(port))
        connected = True
        try:
            while len(output) <= max_bytes:
                chunk = await reader.read(min(16_384, max_bytes + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    error: str | None = None
    try:
        await asyncio.wait_for(exchange(), timeout=timeout_seconds)
    except TimeoutError:
        error = "timeout"
    except OSError as exc:
        error = f"{type(exc).__name__}: {exc}"[:200]

    result = parse_checkmk_agent_output(bytes(output), max_bytes)
    result["port"] = int(port)
    result["tcp_response"] = connected and bool(output)
    if not result["available"]:
        result["error"] = error or (
            "invalid_agent_output" if output else "empty_response"
        )
    return result


# Probe tcp port.
async def _probe_tcp_port(
    address: str,
    *,
    port: int,
    timeout_seconds: float,
) -> dict[str, Any]:
    result: dict[str, Any] = {"available": False, "port": int(port)}
    writer = None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(address, int(port)),
            timeout=timeout_seconds,
        )
        result["available"] = True
    except TimeoutError:
        result["error"] = "timeout"
    except OSError as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:200]
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
    return result


# Probe graph hosts.
async def probe_graph_hosts(
    graph: Mapping[str, Any],
    *,
    concurrency: int,
    timeout_seconds: float,
    snmp_enabled: bool,
    snmp_community: str | Mapping[str, Any],
    snmp_version: str,
    snmp_port: int,
    snmp_retries: int = 0,
    checkmk_agent_enabled: bool,
    checkmk_agent_port: int,
    checkmk_agent_max_bytes: int,
    netconf_enabled: bool,
    netconf_port: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    targets = probe_targets_from_graph(graph)
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    snmp_engine = SnmpEngine() if snmp_enabled else None

    # Probe one.
    async def probe_one(name: str, address: str) -> tuple[str, dict[str, Any]]:
        async with semaphore:
            result: dict[str, Any] = {"address": address}
            calls = []
            call_names = []
            if snmp_engine is not None:
                calls.append(
                    probe_snmp_host(
                        address, host=name,
                        engine=snmp_engine,
                        settings=SimpleNamespace(snmp_community=snmp_community,
                            snmp_version=snmp_version, snmp_port=snmp_port),
                        timeout_seconds=timeout_seconds,
                        retries=snmp_retries,
                    )
                )
                call_names.append("snmp")
            if checkmk_agent_enabled:
                calls.append(
                    _probe_checkmk_agent(
                        address,
                        port=checkmk_agent_port,
                        timeout_seconds=timeout_seconds,
                        max_bytes=checkmk_agent_max_bytes,
                    )
                )
                call_names.append("checkmk_agent")
            if netconf_enabled:
                calls.append(
                    _probe_tcp_port(
                        address,
                        port=netconf_port,
                        timeout_seconds=timeout_seconds,
                    )
                )
                call_names.append("netconf")
            values = await asyncio.gather(*calls)
            result.update(dict(zip(call_names, values, strict=True)))
            return name, result

    try:
        rows = await asyncio.gather(
            *(probe_one(name, address) for name, address in targets.items())
        )
    finally:
        if snmp_engine is not None:
            snmp_engine.close_dispatcher()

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
    netconf_ok = sum(
        1
        for item in results.values()
        if item.get("netconf", {}).get("available")
    )
    logger.info(
        "DISCOVERY_SERVICE_PROBES targets=%d snmp_ok=%d checkmk_agent_ok=%d "
        "linux_agents=%d netconf_ok=%d",
        len(targets),
        snmp_ok,
        agent_ok,
        linux_agents,
        netconf_ok,
    )
    return results, {
        "state": "completed",
        "backend": "python-asyncio",
        "targets": len(targets),
        "snmp_ok": snmp_ok,
        "checkmk_agent_ok": agent_ok,
        "checkmk_linux_agents": linux_agents,
        "netconf_ok": netconf_ok,
    }
