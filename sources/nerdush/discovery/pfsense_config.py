from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import shlex
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nerdush.config import TopologySettings
from .acquisition_errors import safe_detail

from .linux_openssh import (
    _configure_askpass,
    _validate_target,
    inventory_ssh_targets,
    resolve_inventory_ssh_target,
)

SCHEMA = "pfsense-config/v1"
logger = logging.getLogger(__name__)


class PfSenseAcquisitionError(RuntimeError):
    """Publish a transport diagnosis without storing stderr or credential paths."""

    def __init__(self, reason: str, detail: str = ""):
        self.safe_reason = reason
        self.safe_detail = safe_detail(detail)
        super().__init__(reason)


def _proxy_acl(item):
    """Retain proxy match conditions without credential-oriented values."""
    expression = _text(item, "expression")
    value = _text(item, "value")
    redacted = bool(re.search(r"(?:auth|cookie|token|passwd|password|secret|credential)", expression, re.I)
                    or re.search(r"\b(?:authorization|cookie|password|token)\s*[:=]", value, re.I))
    return {"name": _text(item, "name"), "expression": expression,
            "value": None if redacted else value, "redacted": redacted, "negated": _flag(item, "not")}


def _read_config_via_scp(
    target: Any,
    *,
    settings: TopologySettings,
    timeout_seconds: float,
    max_output_bytes: int,
    remote_path: str | None = None,
) -> bytes:
    """Fetch pfSense config through SCP; pfSense SSH accounts expose a menu shell."""
    _validate_target(target)
    known_hosts_path = Path(settings.pfsense_known_hosts_path)
    if not known_hosts_path.is_file():
        raise PfSenseAcquisitionError("pfsense_known_hosts_missing")
    command = [
        "scp",
        "-q",
        "-o",
        f"ConnectTimeout={max(1, int(settings.linux_ssh_connect_timeout_seconds))}",
        "-o",
        "ServerAliveInterval=5",
        "-o",
        "ServerAliveCountMax=1",
        "-o",
        "NumberOfPasswordPrompts=1",
        "-o",
        f"UserKnownHostsFile={known_hosts_path}",
        "-o",
        "StrictHostKeyChecking=yes",
    ]
    if target.password:
        command.extend(
            [
                "-o",
                "BatchMode=no",
                "-o",
                "PreferredAuthentications=publickey,keyboard-interactive,password",
            ]
        )
    else:
        command.extend(
            ["-o", "BatchMode=yes", "-o", "PreferredAuthentications=publickey"]
        )
    if target.private_key_file:
        command.extend(["-o", "IdentitiesOnly=yes", "-i", target.private_key_file])
    command.extend(["-P", str(target.port)])
    if target.ssh_common_args:
        command.extend(shlex.split(target.ssh_common_args))
    with tempfile.TemporaryDirectory(prefix="nerdush-pfsense-scp-") as directory:
        destination = os.path.join(directory, "config.xml")
        source_path = remote_path or "/cf/conf/config.xml"
        command.extend([f"{target.user}@{target.host}:{source_path}", destination])
        environment = os.environ.copy()
        environment["LC_ALL"] = "C"
        started = time.monotonic()
        protocol = "sftp"
        logger.info("pfSense config acquisition started host=%s user=%s port=%s protocol=%s private_key=%s password_fallback=%s",
            target.host, target.user, target.port, protocol, bool(target.private_key_file), bool(target.password))
        try:
            if target.password:
                _configure_askpass(Path(directory), target.password, environment)
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=float(timeout_seconds),
                env=environment,
                check=False,
            )
            detail = completed.stderr.decode("utf-8", errors="replace").casefold()
            unsupported_sftp = any(text in detail for text in (
                "subsystem request failed", "sftp-server: not found", "sftp-server: no such file"))
            unsupported_sftp = unsupported_sftp and not any(text in detail for text in (
                "permission denied", "host key verification failed", "remote host identification has changed"))
            remaining = float(timeout_seconds) - (time.monotonic() - started)
            if completed.returncode and unsupported_sftp and settings.pfsense_scp_legacy_fallback and remaining > 0:
                protocol = "scp"
                logger.info("pfSense config retry host=%s protocol=scp reason=sftp_subsystem_unavailable", target.host)
                completed = subprocess.run([command[0], "-O", *command[1:]],
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=remaining,
                    env=environment, check=False)
        except subprocess.TimeoutExpired as exc:
            logger.warning("pfSense config acquisition timed out host=%s user=%s protocol=%s elapsed_s=%.3f",
                target.host, target.user, protocol, time.monotonic() - started)
            raise PfSenseAcquisitionError("pfsense_scp_timeout") from exc
        if completed.returncode != 0:
            detail = completed.stderr.decode("utf-8", errors="replace")
            failures = (
                ("load key", "private_key_unusable"),
                ("identity file", "private_key_unavailable"),
                ("bad permissions", "private_key_permissions"),
                ("no mutual signature algorithm", "signature_algorithm_mismatch"),
                ("no matching host key type", "host_key_algorithm_mismatch"),
                ("no matching key exchange method", "key_exchange_mismatch"),
                ("subsystem request failed", "sftp_subsystem_unavailable"),
                ("sftp-server: not found", "sftp_subsystem_unavailable"),
                ("permission denied", "authentication_failed"),
                ("host key verification failed", "host_key_verification_failed"),
                ("remote host identification has changed", "host_key_changed"),
                ("could not resolve hostname", "name_resolution_failed"),
                ("connection refused", "connection_refused"), ("no route to host", "no_route_to_host"),
                ("connection timed out", "timeout"), ("no such file", "configuration_file_missing"),
                ("connection reset", "connection_reset"), ("connection closed", "connection_closed"))
            reason = next((code for text, code in failures if text in detail.casefold()), "transport_failed")
            if reason == "authentication_failed":
                if "remote open" in detail.casefold():
                    reason = "configuration_permission_denied"
                elif "dest open" in detail.casefold():
                    reason = "destination_permission_denied"
            diagnosis = safe_detail(detail, secrets=(target.password,))
            logger.warning("pfSense config acquisition failed host=%s user=%s protocol=%s returncode=%s reason=%s detail=%s",
                target.host, target.user, protocol, completed.returncode, reason, diagnosis)
            raise PfSenseAcquisitionError("pfsense_scp_" + reason, diagnosis)
        data = Path(destination).read_bytes()
        if len(data) > max_output_bytes:
            raise PfSenseAcquisitionError("pfsense_config_size_limit")
        logger.info("pfSense config acquisition completed host=%s user=%s protocol=%s bytes=%s elapsed_s=%.3f",
            target.host, target.user, protocol, len(data), time.monotonic() - started)
        return data


SECTIONS = frozenset(
    {
        "summary",
        "system",
        "interfaces",
        "gateways",
        "static_routes",
        "virtual_ips",
        "high_availability",
        "dns",
        "ntp",
        "haproxy",
        "firewall",
        "nat",
        "aliases",
        "packages",
        "certificates",
        "dependencies",
    }
)
_CUSTOM_RECORD_RE = re.compile(
    r'local-data:\s*"(?P<name>[^"\s]+)\s+(?:\d+\s+)?(?:IN\s+)?'
    r'(?P<rrtype>A|AAAA)\s+(?P<value>[^"\s]+)"',
    re.IGNORECASE,
)
_REDIRECT_ZONE_RE = re.compile(
    r'local-zone:\s*"(?P<name>[^"\s]+)"\s+redirect', re.IGNORECASE
)


# Produce text for discovery observations.
def _text(element: ET.Element | None, path: str, default: str = "") -> str:
    if element is None:
        return default
    value = element.findtext(path)
    return str(value or default).strip()


# Check enabled for discovery observations.
def _enabled(value: str) -> bool:
    return str(value).strip().lower() not in {"", "0", "false", "no", "off", "disabled"}


def _flag(element: ET.Element | None, path: str) -> bool:
    """Read pfSense presence flags without treating explicit false text as true."""
    node = element.find(path) if element is not None else None
    return node is not None and (not (node.text or "").strip() or _enabled(node.text))


def _names(value: str) -> list[str]:
    """Split configured interface/server lists while preserving their source order."""
    return list(dict.fromkeys(part for part in re.split(r"[\s,;]+", value) if part))


# Produce safe ip for discovery observations.
def _safe_ip(value: str) -> str | None:
    try:
        return str(ipaddress.ip_address(str(value).strip()))
    except ValueError:
        return None


# Decode custom options.
def _decode_custom_options(value: str) -> str:
    selected = str(value or "").strip()
    if not selected:
        return ""
    try:
        decoded = base64.b64decode(selected, validate=True).decode(
            "utf-8", errors="replace"
        )
    except (ValueError, UnicodeDecodeError):
        return selected
    return decoded


# Produce endpoint for discovery observations.
def _endpoint(address: str, port: str) -> dict[str, Any]:
    try:
        number: int | None = int(port)
    except (TypeError, ValueError):
        number = None
    return {"address": address or None, "port": number}


def parse_pfsense_config(
    xml_data: bytes | str,
    *,
    source_host: str = "",
    observed_at: str | None = None,
) -> dict[str, Any]:
    """Parse a pfSense config into an allow-listed, secret-free document."""
    raw = xml_data.encode("utf-8") if isinstance(xml_data, str) else bytes(xml_data)
    root = ET.fromstring(raw)
    if root.tag != "pfsense":
        raise ValueError("XML root is not pfsense")
    observed = observed_at or datetime.now(timezone.utc).isoformat()
    digest = hashlib.sha256(raw).hexdigest()

    system_node = root.find("system")
    system = {
        "hostname": _text(system_node, "hostname"),
        "domain": _text(system_node, "domain"),
        "timezone": _text(system_node, "timezone"),
        "dns_servers": [
            str(item.text).strip()
            for item in root.findall("system/dnsserver")
            if str(item.text or "").strip()
        ],
    }

    interfaces = []
    for item in root.findall("interfaces/*"):
        interfaces.append(
            {
                "key": item.tag,
                "description": _text(item, "descr"),
                "device": _text(item, "if"),
                "address": _text(item, "ipaddr") or None,
                "prefix": _text(item, "subnet") or None,
                "ipv6_address": _text(item, "ipaddrv6") or None,
                "ipv6_prefix": _text(item, "subnetv6") or None,
                "gateway": _text(item, "gateway") or None,
                "enabled": _flag(item, "enable") or item.tag in {"wan", "lan"},
            }
        )

    gateways = [
        {
            "name": _text(item, "name"),
            "interface": _text(item, "interface"),
            "address": _text(item, "gateway") or None,
            "monitor": _text(item, "monitor") or None,
            "description": _text(item, "descr") or None,
            "monitor_disabled": _flag(item, "monitor_disable"),
            "disabled": _flag(item, "disabled"),
        }
        for item in root.findall("gateways/gateway_item")
    ]
    static_routes = [
        {
            "network": _text(item, "network"),
            "gateway": _text(item, "gateway"),
            "description": _text(item, "descr") or None,
            "disabled": _flag(item, "disabled"),
        }
        for item in root.findall("staticroutes/route")
    ]
    virtual_ips = [
        {
            "address": _text(item, "subnet"),
            "prefix": _text(item, "subnet_bits") or None,
            "mode": _text(item, "mode"),
            "interface": _text(item, "interface"),
            "vhid": _text(item, "vhid") or None,
            "id": _text(item, "uniqid") or None,
            "description": _text(item, "descr") or None,
            "advbase": _text(item, "advbase") or None,
            "advskew": _text(item, "advskew") or None,
        }
        for item in root.findall("virtualip/vip")
    ]

    ha = root.find("hasync")
    synchronized = [
        child.tag.removeprefix("synchronize")
        for child in (list(ha) if ha is not None else [])
        if child.tag.startswith("synchronize") and child.tag not in {"synchronizetoip"}
        and _flag(ha, child.tag)
    ]
    high_availability = {
        "pfsync_enabled": _flag(ha, "pfsyncenabled"),
        "pfsync_interface": _text(ha, "pfsyncinterface") or None,
        "pfsync_peer": _text(ha, "pfsyncpeerip") or None,
        "config_sync_peer": _text(ha, "synchronizetoip") or None,
        "synchronized_sections": sorted(synchronized),
    }

    host_records = []
    for item in [*root.findall("unbound/hosts"), *root.findall("dnsmasq/hosts")]:
        host, domain = _text(item, "host"), _text(item, "domain")
        fqdn = ".".join(part for part in (host, domain) if part).rstrip(".")
        host_records.append(
            {
                "name": fqdn,
                "address": _text(item, "ip"),
                "addresses": _names(_text(item, "ip")),
                "description": _text(item, "descr") or None,
                "aliases": [
                    ".".join(part for part in (_text(alias, "host"), _text(alias, "domain") or domain) if part).rstrip(".")
                    for alias in item.findall("aliases/item")
                    if _text(alias, "host")
                ],
            }
        )
    domain_overrides = [
        {
            "domain": _text(item, "domain"),
            "server": _text(item, "ip"),
            "tls_hostname": _text(item, "tls_hostname") or None,
            "description": _text(item, "descr") or None,
        }
        for item in [*root.findall("unbound/domainoverrides"), *root.findall("dnsmasq/domainoverrides")]
    ]
    custom_options = _decode_custom_options(
        _text(root.find("unbound"), "custom_options")
    )
    redirect_zones = {
        match.group("name").rstrip(".").lower()
        for match in _REDIRECT_ZONE_RE.finditer(custom_options)
    }
    custom_records = [
        {
            "name": match.group("name").rstrip("."),
            "type": match.group("rrtype").upper(),
            "value": match.group("value"),
            "wildcard": match.group("name").rstrip(".").lower() in redirect_zones,
        }
        for match in _CUSTOM_RECORD_RE.finditer(custom_options)
    ]
    dns = {
        "system_servers": system["dns_servers"],
        "unbound_enabled": _flag(root, "unbound/enable"),
        "dnsmasq_enabled": _flag(root, "dnsmasq/enable"),
        "listen_interfaces": _names(_text(root, "unbound/active_interface")),
        "forwarder_listen_interfaces": _names(_text(root, "dnsmasq/interface")),
        "host_records": host_records,
        "domain_overrides": domain_overrides,
        "custom_records": custom_records,
    }

    ntpd = root.find("ntpd")
    preferred = [part for part in re.split(r"[\s,]+", _text(ntpd, "prefer")) if part]
    pools = [part for part in re.split(r"[\s,]+", _text(ntpd, "ispool")) if part]
    time_servers = _names(_text(root, "system/timeservers"))
    ntp = {
        "enabled": _flag(ntpd, "enable") if ntpd is not None and ntpd.find("enable") is not None else None,
        "listen_interfaces": _names(_text(ntpd, "interface")),
        "servers": time_servers,
        "preferred_servers": preferred,
        "pool_servers": pools,
        "orphan_mode": _text(ntpd, "orphan") or None,
    }

    frontends = []
    for item in root.findall("installedpackages/haproxy/ha_backends/item"):
        listeners = [
            _endpoint(_text(ext, "extaddr"), _text(ext, "extaddr_port"))
            for ext in item.findall("a_extaddr/item")
        ]
        frontends.append(
            {
                "name": _text(item, "name"),
                "status": _text(item, "status") or "active",
                "mode": _text(item, "type") or None,
                "listeners": listeners,
                "default_pool": _text(item, "backend_serverpool") or None,
                "primary_frontend": _text(item, "primary_frontend") or None,
                "secondary": _flag(item, "secondary"),
                "acls": [_proxy_acl(acl) for acl in item.findall("ha_acls/item")],
                "actions": [{"action": _text(action, "action"),
                             "backend": _text(action, "use_backendbackend") or None,
                             "condition": _text(action, "acl") or None}
                            for action in item.findall("a_actionitems/item")],
            }
        )
    haproxy_pools = []
    for item in root.findall("installedpackages/haproxy/ha_pools/item"):
        servers = []
        for server in item.findall("ha_servers/item"):
            endpoint = _endpoint(_text(server, "address"), _text(server, "port"))
            endpoint.update(
                {
                    "name": _text(server, "name").rstrip(".") or None,
                    "status": _text(server, "status") or "active",
                }
            )
            servers.append(endpoint)
        haproxy_pools.append(
            {
                "name": _text(item, "name"),
                "balance": _text(item, "balance") or None,
                "health_check": _text(item, "check_type") or None,
                "servers": servers,
            }
        )
    resolvers = [
        {
            "name": _text(item, "name"),
            "address": _text(item, "server"),
            "port": _endpoint("", _text(item, "port") or "53")["port"],
        }
        for item in root.findall("installedpackages/haproxy/dns_resolvers/item")
    ]
    haproxy_root = root.find("installedpackages/haproxy")
    haproxy = {
        "enabled": _flag(haproxy_root, "enable"),
        "carp_device": _text(haproxy_root, "carpdev") or None,
        "frontends": frontends,
        "pools": haproxy_pools,
        "resolvers": resolvers,
    }

    rules = []
    for item in root.findall("filter/rule"):
        rules.append(
            {
                "id": _text(item, "id") or _text(item, "tracker") or None,
                "action": _text(item, "type") or None,
                "interface": _text(item, "interface") or None,
                "protocol": _text(item, "protocol") or None,
                "source": _text(item, "source/address")
                or _text(item, "source/network")
                or "any",
                "destination": _text(item, "destination/address")
                or _text(item, "destination/network")
                or "any",
                "destination_port": _text(item, "destination/port") or None,
                "source_port": _text(item, "source/port") or None,
                "source_negated": _flag(item, "source/not"),
                "destination_negated": _flag(item, "destination/not"),
                "ip_version": _text(item, "ipprotocol") or None,
                "description": _text(item, "descr") or None,
                "disabled": _flag(item, "disabled"),
            }
        )
    firewall = {
        "summary": {
            "total": len(rules),
            "by_action": dict(Counter(rule["action"] or "unknown" for rule in rules)),
            "by_interface": dict(
                Counter(rule["interface"] or "unknown" for rule in rules)
            ),
        },
        "rules": rules,
    }

    outbound_rules = []
    for item in root.findall("nat/outbound/rule"):
        outbound_rules.append(
            {
                "interface": _text(item, "interface") or None,
                "source": _text(item, "source/address") or _text(item, "source/network") or "any",
                "destination": _text(item, "destination/address") or _text(item, "destination/network") or "any",
                "target": _text(item, "target") or None,
                "source_negated": _flag(item, "source/not"),
                "destination_negated": _flag(item, "destination/not"),
                "description": _text(item, "descr") or None,
                "disabled": _flag(item, "disabled"),
            }
        )
    nat = {
        "outbound_mode": _text(root.find("nat/outbound"), "mode"),
        "outbound_rules": outbound_rules,
    }

    aliases = [
        {
            "name": _text(item, "name"),
            "type": _text(item, "type"),
            "values": [part for part in _text(item, "address").split() if part],
            "description": _text(item, "descr") or None,
        }
        for item in root.findall("aliases/alias")
    ]
    packages = [
        {
            "name": _text(item, "name"),
            "version": _text(item, "version") or None,
            "description": _text(item, "descr") or None,
        }
        for item in root.findall("installedpackages/package")
    ]
    certificates = {
        "certificates": [
            {"refid": _text(item, "refid"), "description": _text(item, "descr") or None}
            for item in root.findall("cert")
        ],
        "authorities": [
            {"refid": _text(item, "refid"), "description": _text(item, "descr") or None}
            for item in root.findall("ca")
        ],
    }

    dependencies = _dependencies(
        source_host=source_host or system["hostname"],
        ha=high_availability,
        dns=dns,
        ntp=ntp,
        haproxy=haproxy,
    )
    summary = {
        "interfaces": len(interfaces),
        "gateways": len(gateways),
        "static_routes": len(static_routes),
        "virtual_ips": len(virtual_ips),
        "dns_host_records": len(host_records),
        "dns_domain_overrides": len(domain_overrides),
        "haproxy_frontends": len(frontends),
        "haproxy_active_frontends": sum(
            item["status"] == "active" for item in frontends
        ),
        "haproxy_pools": len(haproxy_pools),
        "haproxy_servers": sum(len(item["servers"]) for item in haproxy_pools),
        "firewall_rules": len(rules),
        "outbound_nat_rules": len(outbound_rules),
        "aliases": len(aliases),
    }
    return {
        "schema": SCHEMA,
        "source": {
            "host": source_host or system["hostname"],
            "config_sha256": digest,
            "observed_at": observed,
            "raw_config_stored": False,
            "configured_services": [name for name, present in (
                ("dns", root.find("unbound") is not None or root.find("dnsmasq") is not None),
                ("ntp", ntpd is not None or bool(time_servers)),
                ("haproxy", haproxy_root is not None),
                ("firewall", root.find("filter") is not None or root.find("nat") is not None),
            ) if present],
        },
        "summary": summary,
        "system": system,
        "interfaces": interfaces,
        "gateways": gateways,
        "static_routes": static_routes,
        "virtual_ips": virtual_ips,
        "high_availability": high_availability,
        "dns": dns,
        "ntp": ntp,
        "haproxy": haproxy,
        "firewall": firewall,
        "nat": nat,
        "aliases": aliases,
        "packages": packages,
        "certificates": certificates,
        "dependencies": dependencies,
    }


# Produce dependencies for discovery observations.
def _dependencies(
    *,
    source_host: str,
    ha: dict[str, Any],
    dns: dict[str, Any],
    ntp: dict[str, Any],
    haproxy: dict[str, Any],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    # Add the requested value.
    def add(relation: str, source: str, target: str, **attributes: Any) -> None:
        if not source or not target:
            return
        key = (relation, source, target)
        if key in seen:
            return
        seen.add(key)
        result.append(
            {
                "relation": relation,
                "from": source,
                "to": target,
                "attributes": attributes,
            }
        )

    for peer in (ha.get("pfsync_peer"), ha.get("config_sync_peer")):
        add("ha_peer", source_host, str(peer or ""))
    for server in dns.get("system_servers", []):
        add("dns_forwards_to", source_host, str(server))
    for item in dns.get("domain_overrides", []):
        add(
            "dns_zone_forwards_to",
            str(item.get("domain") or ""),
            str(item.get("server") or ""),
        )
    for item in [*dns.get("host_records", []), *dns.get("custom_records", [])]:
        add(
            "dns_resolves_to",
            str(item.get("name") or ""),
            str(item.get("address") or item.get("value") or ""),
        )
    for server in [*ntp.get("preferred_servers", []), *ntp.get("pool_servers", [])]:
        add("ntp_uses", source_host, str(server))
    for frontend in haproxy.get("frontends", []):
        frontend_id = f"haproxy-frontend:{source_host}:{frontend.get('name')}"
        for listener in frontend.get("listeners", []):
            add(
                "listens_on",
                frontend_id,
                str(listener.get("address") or ""),
                port=listener.get("port"),
            )
        add("uses_pool", frontend_id, str(frontend.get("default_pool") or ""))
    for pool in haproxy.get("pools", []):
        pool_id = f"haproxy-pool:{source_host}:{pool.get('name')}"
        for server in pool.get("servers", []):
            add(
                "routes_to",
                pool_id,
                str(server.get("address") or server.get("name") or ""),
                port=server.get("port"),
                status=server.get("status"),
            )
    return result


class PfSenseConfigService:
    """Digest-aware pfSense config collector and section query service."""

    # Initialize PfSenseConfigService from the supplied settings and collaborators.
    def __init__(self, redis_client: Any, settings: TopologySettings) -> None:
        self.redis = redis_client
        self.settings = settings
        self.prefix = f"{settings.redis_prefix.rstrip(':')}:pfsense-config:v1"
        self._semaphore = asyncio.Semaphore(settings.pfsense_config_concurrency)

    # Produce inventory hosts for discovery observations.
    def inventory_hosts(self) -> list[str]:
        try:
            return [
                item.name
                for item in inventory_ssh_targets(
                    self.settings.runtime_inventory_path, {"pfsense"}
                )
            ]
        except OSError:
            return []

    # Collect all.
    async def collect_all(
        self, *, force_refresh: bool = False
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        hosts = self.inventory_hosts()
        results = await asyncio.gather(
            *(
                self.refresh(host, force_refresh=force_refresh, discovery=True)
                for host in hosts
            ),
            return_exceptions=True,
        )
        configs: dict[str, dict[str, Any]] = {}
        failures: list[dict[str, str]] = []
        unchanged = 0
        for host, result in zip(hosts, results, strict=True):
            if isinstance(result, Exception):
                failures.append({"host": host, "message": str(result)[:500]})
            elif result.get("error"):
                failures.append(
                    {
                        "host": host,
                        "message": str(result.get("detail") or result["error"])[:500],
                    }
                )
            else:
                configs[host] = result["config"]
                unchanged += int(bool(result.get("unchanged")))
        state = "completed" if not failures else ("partial" if configs else "failed")
        return configs, {
            "state": state,
            "backend": "openssh-config.xml",
            "hosts_targeted": len(hosts),
            "hosts_ok": len(configs),
            "unchanged": unchanged,
            "failures": failures,
        }

    # Refresh the requested value.
    # Collector output is parsed into allow-listed observations before it can enter
    # topology normalization.
    async def refresh(
        self, host: str, *, force_refresh: bool = False, discovery: bool = False
    ) -> dict[str, Any]:
        current = await self._current(host)
        if current is not None and not force_refresh and not discovery:
            return {
                "host": host,
                "cache_hit": True,
                "unchanged": True,
                "config": current,
            }
        target = await asyncio.to_thread(
            resolve_inventory_ssh_target,
            self.settings.runtime_inventory_path,
            host,
            settings=self.settings,
            group_names={"pfsense"},
            default_user="root",
        )
        if target is None:
            return {"error": "pfsense_host_not_found_or_ambiguous", "host": host}
        lock_key = f"{self.prefix}:host-lock:{target.host}"
        cooldown_key = f"{self.prefix}:cooldown:{target.host}"
        token = hashlib.sha256(
            f"{target.host}:{time.monotonic_ns()}".encode()
        ).hexdigest()
        acquired = await self.redis.set(
            lock_key,
            token,
            nx=True,
            ex=self.settings.pfsense_config_lock_ttl_seconds,
        )
        if not acquired:
            if current is not None:
                return {
                    "host": host,
                    "cache_hit": True,
                    "unchanged": True,
                    "config": current,
                }
            return {"error": "pfsense_config_host_busy", "host": host}
        session_attempted = False
        try:
            cooldown_ms = await self.redis.pttl(cooldown_key)
            if cooldown_ms is not None and int(cooldown_ms) > 0:
                if current is not None:
                    return {
                        "host": host,
                        "cache_hit": True,
                        "unchanged": True,
                        "rate_limited": True,
                        "config": current,
                    }
                return {
                    "error": "pfsense_config_rate_limited",
                    "host": host,
                    "retry_after_seconds": round(int(cooldown_ms) / 1000, 3),
                }
            session_attempted = True
            async with self._semaphore:
                raw_config = await asyncio.to_thread(
                    _read_config_via_scp,
                    target,
                    settings=self.settings,
                    timeout_seconds=self.settings.pfsense_config_timeout_seconds,
                    max_output_bytes=self.settings.pfsense_config_max_bytes,
                )
                response = type("SCPResult", (), {"returncode": 0, "stdout": raw_config.decode("utf-8", errors="replace"), "stderr": "", "truncated": False})()
        finally:
            if session_attempted:
                await self.redis.set(
                    cooldown_key,
                    token,
                    px=max(
                        1,
                        int(self.settings.pfsense_config_min_interval_seconds * 1000),
                    ),
                )
            await self.redis.eval(
                "if redis.call('get', KEYS[1]) == ARGV[1] then "
                "return redis.call('del', KEYS[1]) end return 0",
                1,
                lock_key,
                token,
            )
        if response.returncode != 0:
            return {
                "error": "pfsense_config_fetch_failed",
                "host": host,
                "detail": response.stderr[-500:],
            }
        if response.truncated:
            return {"error": "pfsense_config_too_large", "host": host}
        digest = hashlib.sha256(response.stdout.encode("utf-8")).hexdigest()
        if (
            current is not None
            and current.get("source", {}).get("config_sha256") == digest
        ):
            return {
                "host": host,
                "cache_hit": True,
                "unchanged": True,
                "config": current,
            }
        config = await asyncio.to_thread(
            parse_pfsense_config, response.stdout, source_host=target.name
        )
        await self.redis.set(
            f"{self.prefix}:current:{target.name}",
            json.dumps(config, ensure_ascii=False),
            ex=self.settings.generation_ttl_seconds,
        )
        return {
            "host": target.name,
            "cache_hit": False,
            "unchanged": False,
            "config": config,
        }

    # Produce query for discovery observations.
    async def query(
        self,
        host: str,
        section: str,
        *,
        selector: str = "",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        selected = str(section).strip().lower()
        if selected not in SECTIONS:
            return {
                "error": "unsupported_pfsense_section",
                "section": section,
                "allowed": sorted(SECTIONS),
            }
        result = await self.refresh(host, force_refresh=force_refresh)
        if result.get("error"):
            return result
        config = result["config"]
        data = config.get(selected)
        if selector.strip():
            needle = selector.strip().lower()
            if isinstance(data, list):
                data = [
                    item
                    for item in data
                    if needle in json.dumps(item, ensure_ascii=False).lower()
                ]
            elif isinstance(data, dict):
                data = {
                    key: value
                    for key, value in data.items()
                    if needle in key.lower()
                    or needle in json.dumps(value, ensure_ascii=False).lower()
                }
        return {
            "host": host,
            "section": selected,
            "selector": selector or None,
            "cache_hit": result.get("cache_hit", False),
            "config_sha256": config.get("source", {}).get("config_sha256"),
            "observed_at": config.get("source", {}).get("observed_at"),
            "data": data,
        }

    # Produce current for discovery observations.
    async def _current(self, host: str) -> dict[str, Any] | None:
        raw = await self.redis.get(f"{self.prefix}:current:{host}")
        return json.loads(raw) if raw else None
