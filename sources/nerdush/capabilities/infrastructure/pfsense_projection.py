"""Secret-free structural projection from the verified V1 pfSense parser."""
from __future__ import annotations
from typing import Any
from datetime import datetime, timezone
from collections import Counter
import base64
import hashlib
import ipaddress
import re
import xml.etree.ElementTree as ET

SCHEMA = 'pfsense-config/v1'
_CUSTOM_RECORD_RE = re.compile('local-data:\\s*"(?P<name>[^"\\s]+)\\s+(?:\\d+\\s+)?(?:IN\\s+)?(?P<rrtype>A|AAAA)\\s+(?P<value>[^"\\s]+)"', re.IGNORECASE)
_REDIRECT_ZONE_RE = re.compile('local-zone:\\s*"(?P<name>[^"\\s]+)"\\s+redirect', re.IGNORECASE)

def _text(element: ET.Element | None, path: str, default: str='') -> str:
    if element is None:
        return default
    value = element.findtext(path)
    return str(value or default).strip()

def _enabled(value: str) -> bool:
    return str(value).strip().lower() not in {'', '0', 'false', 'off', 'disabled'}

def _safe_ip(value: str) -> str | None:
    try:
        return str(ipaddress.ip_address(str(value).strip()))
    except ValueError:
        return None

def _decode_custom_options(value: str) -> str:
    selected = str(value or '').strip()
    if not selected:
        return ''
    try:
        decoded = base64.b64decode(selected, validate=True).decode('utf-8', errors='replace')
    except (ValueError, UnicodeDecodeError):
        return selected
    return decoded

def _endpoint(address: str, port: str) -> dict[str, Any]:
    try:
        number: int | None = int(port)
    except (TypeError, ValueError):
        number = None
    return {'address': address or None, 'port': number}

def parse_pfsense_config(xml_data: bytes | str, *, source_host: str='', observed_at: str | None=None) -> dict[str, Any]:
    """Parse a pfSense config into an allow-listed, secret-free document."""
    raw = xml_data.encode('utf-8') if isinstance(xml_data, str) else bytes(xml_data)
    if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
        raise ValueError('xml_declarations_forbidden')
    root = ET.fromstring(raw)
    if root.tag != 'pfsense':
        raise ValueError('XML root is not pfsense')
    observed = observed_at or datetime.now(timezone.utc).isoformat()
    digest = hashlib.sha256(raw).hexdigest()
    system_node = root.find('system')
    system = {'hostname': _text(system_node, 'hostname'), 'domain': _text(system_node, 'domain'), 'timezone': _text(system_node, 'timezone'), 'dns_servers': [str(item.text).strip() for item in root.findall('system/dnsserver') if str(item.text or '').strip()]}
    interfaces = []
    for item in root.findall('interfaces/*'):
        interfaces.append({'key': item.tag, 'description': _text(item, 'descr'), 'device': _text(item, 'if'), 'address': _text(item, 'ipaddr') or None, 'prefix': _text(item, 'subnet') or None, 'gateway': _text(item, 'gateway') or None, 'enabled': item.find('enable') is not None or item.tag in {'wan', 'lan'}})
    gateways = [{'name': _text(item, 'name'), 'interface': _text(item, 'interface'), 'address': _text(item, 'gateway') or None, 'monitor': _text(item, 'monitor') or None, 'description': _text(item, 'descr') or None, 'monitor_disabled': item.find('monitor_disable') is not None} for item in root.findall('gateways/gateway_item')]
    static_routes = [{'network': _text(item, 'network'), 'gateway': _text(item, 'gateway'), 'description': _text(item, 'descr') or None} for item in root.findall('staticroutes/route')]
    virtual_ips = [{'address': _text(item, 'subnet'), 'prefix': _text(item, 'subnet_bits') or None, 'mode': _text(item, 'mode'), 'interface': _text(item, 'interface'), 'vhid': _text(item, 'vhid') or None, 'description': _text(item, 'descr') or None} for item in root.findall('virtualip/vip')]
    ha = root.find('hasync')
    synchronized = [child.tag.removeprefix('synchronize') for child in (list(ha) if ha is not None else []) if child.tag.startswith('synchronize') and child.tag not in {'synchronizetoip'}]
    high_availability = {'pfsync_enabled': ha is not None and ha.find('pfsyncenabled') is not None, 'pfsync_interface': _text(ha, 'pfsyncinterface') or None, 'pfsync_peer': _text(ha, 'pfsyncpeerip') or None, 'config_sync_peer': _text(ha, 'synchronizetoip') or None, 'synchronized_sections': sorted(synchronized)}
    host_records = []
    for item in root.findall('unbound/hosts'):
        host, domain = (_text(item, 'host'), _text(item, 'domain'))
        fqdn = '.'.join((part for part in (host, domain) if part)).rstrip('.')
        host_records.append({'name': fqdn, 'address': _text(item, 'ip'), 'description': _text(item, 'descr') or None, 'aliases': [_text(alias, 'host') for alias in item.findall('aliases/item') if _text(alias, 'host')]})
    domain_overrides = [{'domain': _text(item, 'domain'), 'server': _text(item, 'ip'), 'tls_hostname': _text(item, 'tls_hostname') or None, 'description': _text(item, 'descr') or None} for item in root.findall('unbound/domainoverrides')]
    custom_options = _decode_custom_options(_text(root.find('unbound'), 'custom_options'))
    redirect_zones = {match.group('name').rstrip('.').lower() for match in _REDIRECT_ZONE_RE.finditer(custom_options)}
    custom_records = [{'name': match.group('name').rstrip('.'), 'type': match.group('rrtype').upper(), 'value': match.group('value'), 'wildcard': match.group('name').rstrip('.').lower() in redirect_zones} for match in _CUSTOM_RECORD_RE.finditer(custom_options)]
    dns = {'system_servers': system['dns_servers'], 'unbound_enabled': root.find('unbound') is not None, 'host_records': host_records, 'domain_overrides': domain_overrides, 'custom_records': custom_records}
    ntpd = root.find('ntpd')
    preferred = [part for part in re.split('[\\s,]+', _text(ntpd, 'prefer')) if part]
    pools = [part for part in re.split('[\\s,]+', _text(ntpd, 'ispool')) if part]
    ntp = {'enabled': ntpd is not None and ntpd.find('enable') is not None, 'preferred_servers': preferred, 'pool_servers': pools, 'orphan_mode': _text(ntpd, 'orphan') or None}
    frontends = []
    for item in root.findall('installedpackages/haproxy/ha_backends/item'):
        listeners = [_endpoint(_text(ext, 'extaddr'), _text(ext, 'extaddr_port')) for ext in item.findall('a_extaddr/item')]
        frontends.append({'name': _text(item, 'name'), 'status': _text(item, 'status') or 'active', 'mode': _text(item, 'type') or None, 'listeners': listeners, 'default_pool': _text(item, 'backend_serverpool') or None, 'primary_frontend': _text(item, 'primary_frontend') or None})
    haproxy_pools = []
    for item in root.findall('installedpackages/haproxy/ha_pools/item'):
        servers = []
        for server in item.findall('ha_servers/item'):
            endpoint = _endpoint(_text(server, 'address'), _text(server, 'port'))
            endpoint.update({'name': _text(server, 'name').rstrip('.') or None, 'status': _text(server, 'status') or 'active'})
            servers.append(endpoint)
        haproxy_pools.append({'name': _text(item, 'name'), 'balance': _text(item, 'balance') or None, 'health_check': _text(item, 'check_type') or None, 'servers': servers})
    resolvers = [{'name': _text(item, 'name'), 'address': _text(item, 'server'), 'port': int(_text(item, 'port') or 53)} for item in root.findall('installedpackages/haproxy/dns_resolvers/item')]
    haproxy_root = root.find('installedpackages/haproxy')
    haproxy = {'enabled': haproxy_root is not None and haproxy_root.find('enable') is not None, 'carp_device': _text(haproxy_root, 'carpdev') or None, 'frontends': frontends, 'pools': haproxy_pools, 'resolvers': resolvers}
    rules = []
    for item in root.findall('filter/rule'):
        rules.append({'id': _text(item, 'id') or _text(item, 'tracker') or None, 'action': _text(item, 'type') or 'pass', 'interface': _text(item, 'interface') or None, 'protocol': _text(item, 'protocol') or _text(item, 'ipprotocol') or None, 'source': _text(item, 'source/address') or _text(item, 'source/network') or 'any', 'destination': _text(item, 'destination/address') or _text(item, 'destination/network') or 'any', 'destination_port': _text(item, 'destination/port') or None, 'description': _text(item, 'descr') or None, 'disabled': item.find('disabled') is not None})
    firewall = {'summary': {'total': len(rules), 'by_action': dict(Counter((rule['action'] for rule in rules))), 'by_interface': dict(Counter((rule['interface'] or 'unknown' for rule in rules)))}, 'rules': rules}
    outbound_rules = []
    for item in root.findall('nat/outbound/rule'):
        outbound_rules.append({'interface': _text(item, 'interface') or None, 'source': _text(item, 'source/network') or 'any', 'destination': _text(item, 'destination/network') or 'any', 'target': _text(item, 'target') or None, 'description': _text(item, 'descr') or None, 'disabled': item.find('disabled') is not None})
    nat = {'outbound_mode': _text(root.find('nat/outbound'), 'mode'), 'outbound_rules': outbound_rules}
    aliases = [{'name': _text(item, 'name'), 'type': _text(item, 'type'), 'values': [part for part in _text(item, 'address').split() if part], 'description': _text(item, 'descr') or None} for item in root.findall('aliases/alias')]
    packages = [{'name': _text(item, 'name'), 'version': _text(item, 'version') or None, 'description': _text(item, 'descr') or None} for item in root.findall('installedpackages/package')]
    certificates = {'certificates': [{'refid': _text(item, 'refid'), 'description': _text(item, 'descr') or None} for item in root.findall('cert')], 'authorities': [{'refid': _text(item, 'refid'), 'description': _text(item, 'descr') or None} for item in root.findall('ca')]}
    dependencies = _dependencies(source_host=source_host or system['hostname'], ha=high_availability, dns=dns, ntp=ntp, haproxy=haproxy)
    summary = {'interfaces': len(interfaces), 'gateways': len(gateways), 'static_routes': len(static_routes), 'virtual_ips': len(virtual_ips), 'dns_host_records': len(host_records), 'dns_domain_overrides': len(domain_overrides), 'haproxy_frontends': len(frontends), 'haproxy_active_frontends': sum((item['status'] == 'active' for item in frontends)), 'haproxy_pools': len(haproxy_pools), 'haproxy_servers': sum((len(item['servers']) for item in haproxy_pools)), 'firewall_rules': len(rules), 'outbound_nat_rules': len(outbound_rules), 'aliases': len(aliases)}
    return {'schema': SCHEMA, 'source': {'host': source_host or system['hostname'], 'config_sha256': digest, 'observed_at': observed, 'raw_config_stored': False}, 'summary': summary, 'system': system, 'interfaces': interfaces, 'gateways': gateways, 'static_routes': static_routes, 'virtual_ips': virtual_ips, 'high_availability': high_availability, 'dns': dns, 'ntp': ntp, 'haproxy': haproxy, 'firewall': firewall, 'nat': nat, 'aliases': aliases, 'packages': packages, 'certificates': certificates, 'dependencies': dependencies}

def _dependencies(*, source_host: str, ha: dict[str, Any], dns: dict[str, Any], ntp: dict[str, Any], haproxy: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(relation: str, source: str, target: str, **attributes: Any) -> None:
        if not source or not target:
            return
        key = (relation, source, target)
        if key in seen:
            return
        seen.add(key)
        result.append({'relation': relation, 'from': source, 'to': target, 'attributes': attributes})
    for peer in (ha.get('pfsync_peer'), ha.get('config_sync_peer')):
        add('ha_peer', source_host, str(peer or ''))
    for server in dns.get('system_servers', []):
        add('dns_forwards_to', source_host, str(server))
    for item in dns.get('domain_overrides', []):
        add('dns_zone_forwards_to', str(item.get('domain') or ''), str(item.get('server') or ''))
    for item in [*dns.get('host_records', []), *dns.get('custom_records', [])]:
        add('dns_resolves_to', str(item.get('name') or ''), str(item.get('address') or item.get('value') or ''))
    for server in [*ntp.get('preferred_servers', []), *ntp.get('pool_servers', [])]:
        add('ntp_uses', source_host, str(server))
    for frontend in haproxy.get('frontends', []):
        frontend_id = f"haproxy-frontend:{source_host}:{frontend.get('name')}"
        for listener in frontend.get('listeners', []):
            add('listens_on', frontend_id, str(listener.get('address') or ''), port=listener.get('port'))
        add('uses_pool', frontend_id, str(frontend.get('default_pool') or ''))
    for pool in haproxy.get('pools', []):
        pool_id = f"haproxy-pool:{source_host}:{pool.get('name')}"
        for server in pool.get('servers', []):
            add('routes_to', pool_id, str(server.get('address') or server.get('name') or ''), port=server.get('port'), status=server.get('status'))
    return result
