from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import math
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from nerdush.config import TopologySettings

from .netconf_openssh import (
    NetconfRequest,
    NetconfRpcError,
    execute_netconf_requests,
    target_from_inventory,
    xml_reply_data,
)

DIAGNOSTIC_OPERATIONS = frozenset(
    {
        "system",
        "chassis",
        "alarms",
        "environment",
        "routing_engine",
        "storage",
        "interfaces",
        "interface_detail",
        "interface_optics",
        "lldp",
        "lacp",
        "bgp_summary",
        "bgp_neighbor",
        "ospf_neighbors",
        "isis_adjacencies",
        "route",
        "route_summary",
        "arp",
        "mac_table",
        "vlans",
        "config",
        "operational_rpc",
        "uptime",
        "fpc",
        "bfd_sessions",
        "ospf_interfaces",
        "ospf_overview",
        "ipv6_neighbors",
        "ldp_neighbors",
        "security_zones",
    }
)
STABLE_OPERATIONS = frozenset({"system", "chassis", "config"})
CONFIG_HIERARCHIES = frozenset(
    {
        "chassis",
        "ethernet-switching-options",
        "interfaces",
        "policy-options",
        "protocols",
        "routing-instances",
        "routing-options",
        "snmp",
        "switch-options",
        "system",
        "vlans",
    }
)
_INTERFACE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9./:_-]{0,127}$")
_TABLE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_MAC_RE = re.compile(r"^(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")
# Junos maps operational CLI commands to release-specific XML RPC tags. This
# fallback accepts only information getters with no arguments; bulk tables and
# configuration/security data continue to use their guarded, exact selectors.
_OPERATIONAL_RPC_RE = re.compile(r"^get-[a-z][a-z0-9-]{1,90}-information$")
_OPERATIONAL_RPC_DOMAINS = frozenset({
    "system", "chassis", "fpc", "interface", "interfaces", "environment",
    "lldp", "lacp", "bgp", "ospf", "isis", "bfd", "ntp", "snmp", "vlan",
    "virtual-chassis", "pfe", "ethernet-switching",
})
_OPERATIONAL_RPC_RESTRICTED = re.compile(
    r"(?:route|arp|mac|switching-table|forwarding-table|session|flow|log|trace|"
    r"file|configuration|account|user|password|secret|certificate|key|"
    r"community|commit|rollback|rescue|history)", re.IGNORECASE,
)
_REDACTED_KEY_RE = re.compile(
    r"password|secret|community|authentication-key|private-key|encrypted",
    re.IGNORECASE,
)
_RELEASE_LOCK = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


class JuniperNetconfService:
    """Cross-request cached, rate-limited, read-only Junos diagnostics."""

    # Initialize JuniperNetconfService from the supplied settings and collaborators.
    def __init__(self, redis_client: Any, settings: TopologySettings) -> None:
        self.redis = redis_client
        self.settings = settings
        # Invalidate v1 entries produced by the formerly truncated XML parser.
        self.prefix = f"{settings.redis_prefix.rstrip(':')}:netconf-tools:v2"
        self._semaphore = asyncio.Semaphore(
            settings.juniper_netconf_tool_global_concurrency
        )

    # Produce query for discovery observations.
    # Collector output is parsed into allow-listed observations before it can enter
    # topology normalization.
    async def query(
        self,
        host: str,
        operation: str,
        *,
        selector: str = "",
        table: str = "inet.0",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        selected_operation = str(operation).strip().lower()
        try:
            request = build_diagnostic_request(
                selected_operation,
                selector=selector,
                table=table,
            )
        except ValueError as exc:
            return {
                "error": "invalid_netconf_query",
                "host": host,
                "operation": selected_operation,
                "detail": str(exc)[:300],
                "retryable": False,
            }
        try:
            target = await asyncio.to_thread(
                target_from_inventory,
                self.settings.runtime_inventory_path,
                host,
            )
        except OSError as exc:
            return {
                "error": "juniper_inventory_unavailable",
                "host": host,
                "detail": str(exc)[:300],
            }
        if target is None:
            return {
                "error": "juniper_host_not_found_or_ambiguous",
                "host": host,
            }
        arguments = {
            "host": target.name,
            "address": target.host,
            "operation": selected_operation,
            "selector": selector,
            "table": table,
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
            ex=self.settings.juniper_netconf_tool_lock_ttl_seconds,
        )
        if not acquired:
            shared = await self._wait_for_cache(cache_key)
            if shared is not None:
                return shared
            return {
                "error": "netconf_query_in_progress",
                "host": target.name,
                "operation": selected_operation,
                "retry_after_seconds": (
                    self.settings.juniper_netconf_tool_singleflight_wait_seconds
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
                    ex=self.settings.juniper_netconf_tool_lock_ttl_seconds,
                )
            )
            if not host_lock_acquired:
                return {
                    "error": "netconf_host_busy",
                    "host": target.name,
                    "operation": selected_operation,
                }

            cooldown_ms = await self.redis.pttl(cooldown_key)
            if cooldown_ms is not None and int(cooldown_ms) > 0:
                return {
                    "error": "netconf_rate_limited",
                    "host": target.name,
                    "operation": selected_operation,
                    "retry_after_seconds": round(int(cooldown_ms) / 1000, 3),
                    "force_refresh_bypasses_rate_limit": False,
                }
            session_attempted = True
            try:
                async with self._semaphore:
                    replies = await asyncio.to_thread(
                        execute_netconf_requests,
                        target,
                        (request,),
                        ssh_binary=self.settings.juniper_netconf_ssh_binary,
                        ssh_common_args=self.settings.juniper_netconf_ssh_common_args,
                        timeout_seconds=self.settings.juniper_netconf_timeout_seconds,
                    )
                reply = replies.get(request.message_id)
                if reply is None:
                    raise RuntimeError(f"{request.message_id} reply was not received")
                data = _redact(xml_reply_data(reply))
            except NetconfRpcError as exc:
                return {
                    "error": "netconf_rpc_error",
                    "host": target.name,
                    "address": target.host,
                    "operation": selected_operation,
                    "rpc": request.body.split(">", 1)[0].lstrip("<"),
                    "selector": selector or None,
                    "rpc_error": _redact(exc.details),
                    "retryable": False,
                }
            except (OSError, RuntimeError) as exc:
                return {
                    "error": "netconf_transport_error",
                    "host": target.name,
                    "address": target.host,
                    "operation": selected_operation,
                    "rpc": request.body.split(">", 1)[0].lstrip("<"),
                    "selector": selector or None,
                    "detail": str(exc)[:300],
                    "retryable": True,
                }
            collected_epoch = time.time()
            result = {
                "host": target.name,
                "address": target.host,
                "source": "openssh-netconf",
                "operation": selected_operation,
                "rpc": request.body.split(">", 1)[0].lstrip("<"),
                "selector": selector or None,
                "collected_at": datetime.fromtimestamp(
                    collected_epoch, tz=timezone.utc
                ).isoformat(),
                "collected_epoch": collected_epoch,
                "cache_hit": False,
                "data": data,
            }
            ttl = (
                self.settings.juniper_netconf_tool_stable_cache_ttl_seconds
                if selected_operation in STABLE_OPERATIONS
                else self.settings.juniper_netconf_tool_dynamic_cache_ttl_seconds
            )
            await self.redis.set(
                cache_key,
                json.dumps(result, ensure_ascii=False),
                ex=ttl,
            )
            return result
        finally:
            if host_lock_acquired and session_attempted:
                # Start the quiet period after the session finishes. A slow RPC
                # therefore cannot be followed immediately by another query.
                await self.redis.set(
                    cooldown_key,
                    token,
                    px=max(
                        1,
                        math.ceil(
                            self.settings.juniper_netconf_tool_min_interval_seconds
                            * 1000
                        ),
                    ),
                )
            if host_lock_acquired:
                await self.redis.eval(_RELEASE_LOCK, 1, host_lock, token)
            await self.redis.eval(_RELEASE_LOCK, 1, query_lock, token)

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
            time.monotonic()
            + self.settings.juniper_netconf_tool_singleflight_wait_seconds
        )
        while time.monotonic() < deadline:
            cached = await self._cached(key)
            if cached is not None:
                return cached
            await asyncio.sleep(0.2)
        return None


# Build diagnostic request.
def build_diagnostic_request(
    operation: str,
    *,
    selector: str = "",
    table: str = "inet.0",
) -> NetconfRequest:
    if operation not in DIAGNOSTIC_OPERATIONS:
        raise ValueError(f"unsupported read-only NETCONF operation: {operation}")
    selected = str(selector).strip()
    message_id = f"nerdush-tool-{operation}"
    if operation == "system":
        body = "<get-system-information/>"
    elif operation == "chassis":
        body = "<get-chassis-inventory><detail/></get-chassis-inventory>"
    elif operation == "alarms":
        body = "<get-alarm-information/>"
    elif operation == "environment":
        body = "<get-environment-information/>"
    elif operation == "routing_engine":
        body = "<get-route-engine-information/>"
    elif operation == "storage":
        body = "<get-system-storage/>"
    elif operation in {"interfaces", "interface_detail"}:
        interface = (
            _required_interface(selected)
            if operation == "interface_detail"
            else _optional_interface(selected)
        )
        detail = "<detail/>" if operation == "interface_detail" else "<terse/>"
        body = (
            f"<get-interface-information>{detail}"
            f"{_optional_tag('interface-name', interface)}"
            "</get-interface-information>"
        )
    elif operation == "interface_optics":
        interface = _required_interface(selected)
        body = (
            "<get-interface-optics-diagnostics-information>"
            f"<interface-name>{_xml_text(interface)}</interface-name>"
            "</get-interface-optics-diagnostics-information>"
        )
    elif operation == "lldp":
        interface = _optional_interface(selected)
        body = (
            "<get-lldp-neighbors-information>"
            f"{_optional_tag('interface-name', interface)}"
            "</get-lldp-neighbors-information>"
        )
    elif operation == "lacp":
        interface = _optional_interface(selected)
        body = (
            "<get-lacp-interface-information>"
            f"{_optional_tag('interface-name', interface)}"
            "</get-lacp-interface-information>"
        )
    elif operation == "bgp_summary":
        body = "<get-bgp-summary-information/>"
    elif operation == "bgp_neighbor":
        neighbor = str(ipaddress.ip_address(_required_selector(selected, operation)))
        body = (
            "<get-bgp-neighbor-information>"
            f"<neighbor-address>{neighbor}</neighbor-address>"
            "</get-bgp-neighbor-information>"
        )
    elif operation == "ospf_neighbors":
        body = "<get-ospf-neighbor-information/>"
    elif operation == "isis_adjacencies":
        body = "<get-isis-adjacency-information/>"
    elif operation == "route_summary":
        body = "<get-route-summary-information/>"
    elif operation == "route":
        destination = str(
            ipaddress.ip_network(_required_selector(selected, operation), strict=False)
        )
        selected_table = _validated_table(table)
        table_filter = (
            f"<table>{_xml_text(selected_table)}</table>"
            if selected_table != "inet.0"
            else ""
        )
        body = (
            "<get-route-information>"
            f"<destination>{destination}</destination>"
            f"{table_filter}</get-route-information>"
        )
    elif operation == "arp":
        address = str(ipaddress.ip_address(_required_selector(selected, operation)))
        body = (
            "<get-arp-table-information><no-resolve/>"
            f"<hostname>{address}</hostname>"
            "</get-arp-table-information>"
        )
    elif operation == "mac_table":
        mac = _required_selector(selected, operation)
        if not _MAC_RE.fullmatch(mac):
            raise ValueError("mac_table selector must be one exact MAC address")
        body = (
            "<get-ethernet-switching-table-information>"
            f"<mac-address>{_xml_text(mac.lower())}</mac-address>"
            "</get-ethernet-switching-table-information>"
        )
    elif operation == "vlans":
        body = "<get-vlan-information/>"
    elif operation in {
        "uptime", "fpc", "bfd_sessions", "ospf_interfaces", "ospf_overview",
        "ipv6_neighbors", "ldp_neighbors", "security_zones",
    }:
        if selected:
            raise ValueError(f"{operation} does not accept a selector")
        tag = {
            "uptime": "get-system-uptime-information",
            "fpc": "get-fpc-information",
            "bfd_sessions": "get-bfd-session-information",
            "ospf_interfaces": "get-ospf-interface-information",
            "ospf_overview": "get-ospf-overview-information",
            "ipv6_neighbors": "get-ipv6-nd-information",
            "ldp_neighbors": "get-ldp-neighbor-information",
            "security_zones": "get-zones-information",
        }[operation]
        body = f"<{tag}/>"
    elif operation == "operational_rpc":
        rpc = _required_selector(selected, operation)
        if (
            not _OPERATIONAL_RPC_RE.fullmatch(rpc)
            or not any(rpc.startswith(f"get-{domain}-") for domain in _OPERATIONAL_RPC_DOMAINS)
            or _OPERATIONAL_RPC_RESTRICTED.search(rpc)
        ):
            raise ValueError("operational_rpc requires a permitted read-only Junos information RPC tag")
        body = f"<{rpc}/>"
    else:
        hierarchy = _required_selector(selected, operation)
        if hierarchy not in CONFIG_HIERARCHIES:
            raise ValueError(
                "config selector must be one allowed top-level hierarchy: "
                + ", ".join(sorted(CONFIG_HIERARCHIES))
            )
        body = (
            '<get-configuration database="committed" format="set">'
            f"<configuration><{hierarchy}/></configuration>"
            "</get-configuration>"
        )
    return NetconfRequest(message_id, body)


# Produce required selector for discovery observations.
def _required_selector(value: str, operation: str) -> str:
    if not value:
        raise ValueError(f"{operation} requires a selector")
    return value


# Produce required interface for discovery observations.
def _required_interface(value: str) -> str:
    selected = _required_selector(value, "interface operation")
    if not _INTERFACE_RE.fullmatch(selected):
        raise ValueError("invalid Junos interface name")
    return selected


# Produce optional interface for discovery observations.
def _optional_interface(value: str) -> str:
    return _required_interface(value) if value else ""


# Produce validated table for discovery observations.
def _validated_table(value: str) -> str:
    selected = str(value).strip()
    if not _TABLE_RE.fullmatch(selected):
        raise ValueError("invalid Junos routing table")
    return selected


# Produce optional tag for discovery observations.
def _optional_tag(name: str, value: str) -> str:
    return f"<{name}>{_xml_text(value)}</{name}>" if value else ""


# Format the xml text from value.
def _xml_text(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


# Redact the requested value.
def _redact(value: Any, *, key: str = "") -> Any:
    if _REDACTED_KEY_RE.search(key):
        return "<redacted>"
    if isinstance(value, dict):
        return {
            str(item): _redact(content, key=str(item))
            for item, content in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        lines = []
        for line in value.splitlines() or [value]:
            if _REDACTED_KEY_RE.search(line):
                lines.append("<redacted configuration line>")
            else:
                lines.append(line)
        return "\n".join(lines)
    return value
