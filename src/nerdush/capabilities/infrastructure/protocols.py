"""Read-only domain IO. Locators come from configured inventory, never model text."""

import asyncio
from dataclasses import dataclass, field
import ipaddress
import json
import re
import shlex
import xml.etree.ElementTree as ET

from .livestatus import LivestatusClient


@dataclass(frozen=True)
class Asset:
    name: str
    aliases: tuple[str, ...] = ()
    address: str = ''
    platform: str = 'checkmk'
    ssh_user: str = ''
    ssh_port: int = 22
    private_key: str = field(default='', repr=False)
    known_hosts: str = ''
    groups: tuple[str, ...] = ()
    hardware: str = '{}'
    observed_at: str = ''

    def __post_init__(self):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]*', self.name):
            raise ValueError('invalid_inventory_name')
        if self.address:
            ipaddress.ip_address(self.address)
        if self.ssh_user and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*', self.ssh_user):
            raise ValueError('invalid_ssh_user')
        if not 1 <= self.ssh_port <= 65535 or self.platform not in {'checkmk', 'linux', 'junos', 'pfsense'}:
            raise ValueError('invalid_asset_platform_or_port')
        if not isinstance(json.loads(self.hardware), dict):
            raise ValueError('invalid_hardware_document')


async def process(argv, *, data=None, timeout=30):
    child = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(child.communicate(data), timeout)
    except BaseException:
        if child.returncode is None:
            child.kill()
        await child.communicate()
        raise
    if child.returncode:
        raise OSError('read_only_process_failed')  # stderr may contain credentials/locators
    return stdout.decode('utf-8', errors='strict')


LINUX = {
    'system': "LC_ALL=C; uname -a; cat /proc/uptime /proc/loadavg /etc/os-release",
    'hardware': "LC_ALL=C; cat /proc/cpuinfo /proc/meminfo; for p in sys_vendor product_name product_uuid; do printf '\\n%s\\n' \"$p\"; cat /sys/class/dmi/id/\"$p\"; done",
    'interfaces': 'LC_ALL=C; ip -j -s address show; ip -j route show',
    'storage': 'LC_ALL=C; lsblk -J -b -O; df -P -B1; cat /proc/mounts /proc/diskstats',
    'zfs': "LC_ALL=C; zpool status -P; zpool list -Hp; zpool iostat -v -p; zfs list -Hp -t filesystem,volume,snapshot -o name,type,used,available,referenced,mountpoint; zfs get -Hp all",
    'diagnostics': 'LC_ALL=C; cat /proc/meminfo /proc/vmstat /proc/pressure/cpu /proc/pressure/memory /proc/pressure/io; systemctl --failed --no-pager; dmesg --color=never',
    'logs': 'LC_ALL=C; journalctl --since today --no-pager --output=json',
}
JUNOS = {
    'system': '<get-system-information/>',
    'chassis': '<get-chassis-inventory/>',
    'interfaces': '<get-interface-information><extensive/></get-interface-information>',
    'diagnostics': '<get-system-alarm-information/>',
    'committed_config': '<get-config><source><running/></source></get-config>',
}


class SSHReader:
    def __init__(self, *, execute=process, binary='ssh'):
        self.execute, self.binary = execute, binary

    def argv(self, asset):
        if not asset.address or not asset.ssh_user or not asset.known_hosts:
            raise ValueError('ssh_identity_not_configured')
        result = [self.binary, '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'UserKnownHostsFile=' + asset.known_hosts, '-o', 'ConnectTimeout=10',
            '-p', str(asset.ssh_port)]
        if asset.private_key:
            result += ['-i', asset.private_key]
        return result + [asset.ssh_user + '@' + asset.address]

    async def read(self, asset, section):
        if asset.platform == 'linux':
            if section not in LINUX:
                raise ValueError('linux_operation_not_registered')
            output = await self.execute(self.argv(asset) + ['sh -c ' + shlex.quote('set -e; ' + LINUX[section])], timeout=60)
            return {'source': 'openssh-fixed-readonly', 'host': asset.name, 'section': section, 'stdout': output}
        if asset.platform == 'pfsense' and section == 'config':
            output = await self.execute(self.argv(asset) + ['cat /conf/config.xml'], timeout=60)
            # Config contains secrets. Return a structural projection with secrets removed,
            # and retain that same safe source; never expose credential-bearing XML.
            return {'source': 'pfsense-config', 'host': asset.name, 'config': safe_xml(output)}
        if asset.platform == 'junos' and section in JUNOS:
            hello = '<hello xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><capabilities><capability>urn:ietf:params:netconf:base:1.0</capability></capabilities></hello>'
            rpc = '<rpc xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" message-id="1">' + JUNOS[section] + '</rpc>'
            close = '<rpc xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" message-id="2"><close-session/></rpc>'
            frames = ']]>]]>'.join((hello, rpc, close, ''))
            argv = self.argv(asset)
            output = await self.execute(argv[:-1] + ['-s', argv[-1], 'netconf'], data=frames.encode(), timeout=60)
            roots = [parse_xml(part.strip()) for part in output.split(']]>]]>') if part.strip()]
            if (not roots or roots[0].tag.rsplit('}',1)[-1] != 'hello'
                    or not any(e.tag.rsplit('}',1)[-1] == 'capability' and
                        e.text == 'urn:ietf:params:netconf:base:1.0' for e in roots[0].iter())):
                raise ValueError('netconf_base_1_0_not_negotiated')
            replies = [root for root in roots if root.tag.rsplit('}',1)[-1] == 'rpc-reply' and root.attrib.get('message-id') == '1']
            if len(replies) != 1 or any(e.tag.rsplit('}',1)[-1] == 'rpc-error' for e in replies[0].iter()):
                raise ValueError('netconf_reply_failed')
            # Config and system data follow the same redaction policy.
            return {'source': 'netconf-readonly', 'host': asset.name, 'section': section, 'data': xml_value(replies[0])}
        raise ValueError('source_operation_not_supported')


def parse_xml(text):
    if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
        raise ValueError('xml_declarations_forbidden')
    return ET.fromstring(text)


def secret_name(name):
    name = name.rsplit('}', 1)[-1].lower()
    return name in {'prv', 'psk', 'key', 'otp_seed'} or any(marker in name for marker in (
        'password', 'passwd', 'secret', 'private-key', 'shared-key', 'token', 'community',
        'preshared', 'priv', 'keytab', 'passphrase'))


def xml_value(node):
    if secret_name(node.tag):
        return '[redacted]'
    children = list(node)
    attributes = {k: '[redacted]' if secret_name(k) else v for k,v in node.attrib.items()}
    if not children:
        return {'attributes': attributes, 'text': node.text or ''} if attributes else node.text or ''
    # Preserve repeated nodes; no dict overwrite of interfaces/rules/users.
    values = [{'name': child.tag.rsplit('}', 1)[-1], 'value': xml_value(child)} for child in children]
    return {'attributes': attributes, 'children': values} if attributes else values


def safe_xml(text):
    return xml_value(parse_xml(text))


HOST_COLUMNS = ['name','alias','address','state','state_type','groups','parents','plugin_output','last_check','last_state_change','acknowledged','scheduled_downtime_depth']
SERVICE_COLUMNS = ['host_name','description','state','state_type','plugin_output','long_plugin_output','perf_data','last_check','last_state_change','acknowledged','scheduled_downtime_depth']


class CheckmkReader:
    def __init__(self, client: LivestatusClient):
        self.client = client

    async def read(self, section, names):
        # Independent exact equality requests avoid regex injection and selection caps.
        async def rows(table, columns, key):
            batches = await asyncio.gather(*(self.client.query(table, columns,
                [key + ' = ' + self.client.safe_value(name)]) for name in names))
            return [row for batch in batches for row in batch]
        hosts = await rows('hosts', HOST_COLUMNS, 'name')
        if sorted(h['name'] for h in hosts) != sorted(names):
            raise ValueError('checkmk_host_identity_missing_or_ambiguous')
        for host in hosts:
            host['state_name'] = {0:'UP',1:'DOWN',2:'UNREACHABLE',3:'PENDING'}.get(host['state'], 'UNKNOWN')
        services = [] if section == 'groups' else await rows('services', SERVICE_COLUMNS, 'host_name')
        if any(s['host_name'] not in names for s in services):
            raise ValueError('checkmk_returned_unrequested_host')
        summary = {'hosts': len(hosts), 'services': len(services),
            'host_states': {str(state): sum(h['state'] == state for h in hosts) for state in range(4)},
            'service_states': {str(state): sum(s['state'] == state for s in services) for state in range(4)}}
        if section == 'critical':
            services = [s for s in services if s['state'] == 2 and s['state_type'] == 1 and not s['acknowledged'] and not s['scheduled_downtime_depth']]
            hosts = [h for h in hosts if h['state'] in (1, 2) and h['state_type'] == 1 and not h['acknowledged'] and not h['scheduled_downtime_depth']]
        if section == 'groups' and any(not isinstance(h.get('groups'), list) for h in hosts):
            raise ValueError('checkmk_membership_unavailable')
        return {'source': 'checkmk_livestatus', 'hosts': hosts, 'services': services, 'summary': summary}


class NetworkReader:
    def __init__(self, *, allowed_ports=(22, 80, 443), connect=asyncio.open_connection, execute=process):
        self.ports, self.connect, self.execute = tuple(allowed_ports), connect, execute

    async def read(self, asset, operation):
        address = str(ipaddress.ip_address(asset.address))
        if operation == 'ping':
            output = await self.execute(['ping', '-n', '-c', '3', '-W', '3', address], timeout=15)
            return {'source': 'icmp', 'address': address, 'output': output}
        if operation == 'trace':
            output = await self.execute(['traceroute', '-n', '-m', '16', '-w', '2', address], timeout=45)
            return {'source': 'traceroute', 'address': address, 'output': output}
        if operation != 'ports':
            raise ValueError('network_operation_not_registered')
        results = []
        for port in self.ports:
            try:
                _, writer = await asyncio.wait_for(self.connect(address, port), 5)
                writer.close()
                await writer.wait_closed()
                status = 'open'
            except ConnectionRefusedError:
                status = 'refused'
            except (TimeoutError, OSError):
                status = 'unreachable'
            results.append({'port': port, 'status': status})
        return {'source': 'tcp-connect', 'address': address, 'ports': results}
