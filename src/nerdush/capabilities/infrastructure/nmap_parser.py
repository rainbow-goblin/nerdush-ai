"""Pure Nmap parser adapted from the verified V1 source; wire XML is also retained."""
from __future__ import annotations
from typing import Any
import ipaddress
import xml.etree.ElementTree as ET

class NmapParser:

    @classmethod
    def _empty_nmap_row(cls, ip: str) -> dict[str, Any]:
        return {'ip': ip, 'hostname': '', 'mac': '', 'mac_vendor': '', 'os': None, 'uptime': None, 'distance': None, 'ports': [], 'host_scripts': {}, 'trace': []}

    @classmethod
    def _parse_nmap_xml(cls, root: ET.Element) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for host in root.findall('host'):
            status = host.find('status')
            if status is not None and status.get('state') not in (None, 'up'):
                continue
            ipv4 = ''
            mac = ''
            mac_vendor = ''
            for address in host.findall('address'):
                addrtype = address.get('addrtype')
                if addrtype == 'ipv4':
                    ipv4 = address.get('addr', '')
                elif addrtype == 'mac':
                    mac = address.get('addr', '').lower()
                    mac_vendor = address.get('vendor', '')
            if not ipv4:
                continue
            hostname = ''
            hostnames = host.find('hostnames')
            if hostnames is not None:
                preferred = hostnames.find('hostname')
                if preferred is not None:
                    hostname = preferred.get('name', '')
            ports: list[dict[str, Any]] = []
            ports_element = host.find('ports')
            if ports_element is not None:
                for port in ports_element.findall('port'):
                    state = port.find('state')
                    if state is not None and state.get('state') != 'open':
                        continue
                    service = port.find('service')
                    scripts = {script.get('id', ''): script.get('output', '') for script in port.findall('script') if script.get('id')}
                    service_data: dict[str, Any] = {}
                    if service is not None:
                        for key in ('name', 'product', 'version', 'extrainfo', 'ostype', 'method', 'conf', 'tunnel', 'hostname', 'devicetype'):
                            value = service.get(key)
                            if value:
                                service_data[key] = value
                        cpes = [cpe.text.strip() for cpe in service.findall('cpe') if cpe.text and cpe.text.strip()]
                        if cpes:
                            service_data['cpe'] = cpes
                    port_row = {'protocol': port.get('protocol', ''), 'port': int(port.get('portid', '0')), 'state': 'open', 'reason': state.get('reason', '') if state is not None else '', 'service': service_data}
                    if scripts:
                        port_row['scripts'] = scripts
                    ports.append(port_row)
            host_scripts: dict[str, str] = {}
            hostscript = host.find('hostscript')
            if hostscript is not None:
                host_scripts = {script.get('id', ''): script.get('output', '') for script in hostscript.findall('script') if script.get('id')}
            os_data = cls._parse_os(host.find('os'))
            uptime_element = host.find('uptime')
            uptime = None
            if uptime_element is not None:
                uptime = {'seconds': int(uptime_element.get('seconds', '0') or 0), 'lastboot': uptime_element.get('lastboot', '')}
            distance_element = host.find('distance')
            distance = None
            if distance_element is not None and distance_element.get('value'):
                try:
                    distance = int(distance_element.get('value', '0'))
                except ValueError:
                    distance = None
            trace = []
            trace_element = host.find('trace')
            if trace_element is not None:
                for hop in trace_element.findall('hop'):
                    trace.append({'ttl': int(hop.get('ttl', '0') or 0), 'ip': hop.get('ipaddr', ''), 'rtt_ms': cls._float_or_none(hop.get('rtt')), 'hostname': hop.get('host', '')})
            rows.append({'ip': ipv4, 'hostname': hostname, 'mac': mac, 'mac_vendor': mac_vendor, 'os': os_data, 'uptime': uptime, 'distance': distance, 'ports': sorted(ports, key=lambda item: (item['protocol'], item['port'])), 'host_scripts': host_scripts, 'trace': trace})
        return sorted(rows, key=lambda row: int(ipaddress.ip_address(row['ip'])))

    @staticmethod
    def _parse_os(os_element: ET.Element | None) -> dict[str, Any] | None:
        if os_element is None:
            return None
        matches = os_element.findall('osmatch')
        if not matches:
            return None

        def accuracy(element: ET.Element) -> int:
            try:
                return int(element.get('accuracy', '0'))
            except ValueError:
                return 0
        best = max(matches, key=accuracy)
        classes = []
        for osclass in best.findall('osclass'):
            item: dict[str, Any] = {}
            for key in ('type', 'vendor', 'osfamily', 'osgen', 'accuracy'):
                value = osclass.get(key)
                if value:
                    item[key] = value
            cpes = [cpe.text.strip() for cpe in osclass.findall('cpe') if cpe.text and cpe.text.strip()]
            if cpes:
                item['cpe'] = cpes
            classes.append(item)
        return {'name': best.get('name', ''), 'accuracy': accuracy(best), 'classes': classes}

    @staticmethod
    def _float_or_none(value: str | None) -> float | None:
        if value in (None, ''):
            return None
        try:
            return float(value)
        except ValueError:
            return None

    @classmethod
    def _merge_fast_deep_rows(cls, ip: str, fast: dict[str, Any] | None, deep: dict[str, Any] | None) -> dict[str, Any]:
        """Use fast TCP openness as current truth and deep data as enrichment."""
        if fast is None and deep is None:
            return cls._empty_nmap_row(ip)
        if fast is None:
            return dict(deep or cls._empty_nmap_row(ip))
        if deep is None:
            return dict(fast)
        result = dict(deep)
        result['ip'] = ip
        if fast.get('hostname'):
            result['hostname'] = fast['hostname']
        if not result.get('mac') and fast.get('mac'):
            result['mac'] = fast['mac']
            result['mac_vendor'] = fast.get('mac_vendor', '')
        deep_ports = {(item.get('protocol'), int(item.get('port', 0))): item for item in deep.get('ports', [])}
        ports: list[dict[str, Any]] = []
        for fast_port in fast.get('ports', []):
            key = (fast_port.get('protocol'), int(fast_port.get('port', 0)))
            enriched = dict(deep_ports.get(key, {}))
            enriched.update(fast_port)
            deep_service = deep_ports.get(key, {}).get('service', {})
            fast_service = fast_port.get('service', {})
            service = dict(deep_service) if isinstance(deep_service, dict) else {}
            if isinstance(fast_service, dict):
                service.update(fast_service)
            enriched['service'] = service
            if 'scripts' in deep_ports.get(key, {}) and 'scripts' not in enriched:
                enriched['scripts'] = deep_ports[key]['scripts']
            ports.append(enriched)
        ports.extend((item for item in deep.get('ports', []) if item.get('protocol') == 'udp'))
        result['ports'] = sorted(ports, key=lambda item: (str(item.get('protocol', '')), int(item.get('port', 0))))
        return result

    @staticmethod
    def _merge_ports(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> list[dict[str, Any]]:
        merged = {(item.get('protocol'), int(item.get('port', 0))): item for item in [*left, *right]}
        return [merged[key] for key in sorted(merged)]

    @staticmethod
    def _merge_script_maps(left: dict[str, str], right: dict[str, str]) -> dict[str, str]:
        result = dict(left)
        result.update(right)
        return result
