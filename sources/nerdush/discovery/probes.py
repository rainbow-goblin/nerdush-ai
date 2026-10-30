from __future__ import annotations

import asyncio
import ipaddress
import re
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


SECTION_RE = re.compile(r"^<<<([^>]+)>>>")
AGENT_OS_RE = re.compile(r"^(?:AgentOS|OS)\s*:\s*(.+)$", re.IGNORECASE)
SYS_DESCR_OID = "1.3.6.1.2.1.1.1.0"
SYS_OBJECT_ID_OID = "1.3.6.1.2.1.1.2.0"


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
