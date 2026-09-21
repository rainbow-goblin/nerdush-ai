"""Read-only domain IO. Locators come from configured inventory, never model text."""

import asyncio
from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import signal
from tempfile import TemporaryDirectory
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
    password: str = field(default='', repr=False)
    password_env: str = field(default='', repr=False)
    known_hosts: str = ''
    ssh_common_args: str = field(default='', repr=False)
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
        if self.password_env and not re.fullmatch('[A-Z_][A-Z0-9_]*', self.password_env):
            raise ValueError('invalid_password_environment_name')
        if '\x00' in self.password or '\x00' in self.ssh_common_args:
            raise ValueError('invalid_ssh_secret_or_arguments')


async def process(argv, *, data=None, timeout=30, env=None, allowed_codes=(0,)):
    child = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env, start_new_session=True)
    try:
        stdout, stderr = await asyncio.wait_for(child.communicate(data), timeout)
    except BaseException:
        if child.returncode is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await child.communicate()
        raise
    if child.returncode not in allowed_codes:
        raise OSError('read_only_process_failed')  # stderr may contain credentials/locators
    return stdout.decode('utf-8', errors='strict')


_NETCONF_END = b']]>]]>'


async def _netconf_frame(reader, buffer, maximum):
    """Read one complete NETCONF 1.0 frame without StreamReader's line limit."""
    while True:
        boundary = buffer.find(_NETCONF_END)
        if boundary >= 0:
            if boundary > maximum:
                raise ValueError('source_output_exceeds_configured_limit')
            frame = bytes(buffer[:boundary])
            del buffer[:boundary + len(_NETCONF_END)]
            if not frame.strip():
                raise ValueError('netconf_empty_frame')
            return frame
        chunk = await reader.read(65536)
        if not chunk:
            raise ValueError('netconf_frame_incomplete')
        buffer.extend(chunk)
        if len(buffer) > maximum + len(_NETCONF_END):
            raise ValueError('source_output_exceeds_configured_limit')


async def netconf_session(argv, *, hello, rpc, close, timeout, maximum, env=None):
    """Exchange NETCONF frames in protocol order over one interactive SSH session."""
    child = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
        start_new_session=True)
    stderr_task = asyncio.create_task(child.stderr.read())

    async def exchange():
        buffer = bytearray()
        child.stdin.write(hello.encode('utf-8') + _NETCONF_END)
        await child.stdin.drain()
        server_hello = await _netconf_frame(child.stdout, buffer, maximum)

        child.stdin.write(rpc.encode('utf-8') + _NETCONF_END)
        await child.stdin.drain()
        rpc_reply = await _netconf_frame(child.stdout, buffer, maximum)

        try:
            child.stdin.write(close.encode('utf-8') + _NETCONF_END)
            await child.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        child.stdin.close()
        try:
            await child.stdin.wait_closed()
        except (BrokenPipeError, ConnectionResetError):
            pass
        # The requested data is already complete. Drain, but do not parse or
        # require, the close-session reply: some Junos releases close SSH after
        # emitting only a partial final frame.
        await child.stdout.read()
        await child.wait()
        await stderr_task
        return tuple(frame.decode('utf-8', errors='strict') for frame in
                     (server_hello, rpc_reply))

    try:
        return await asyncio.wait_for(exchange(), timeout)
    except BaseException:
        if child.returncode is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await child.wait()
        await stderr_task
        raise


def _bounded_output(value, maximum):
    if len(value.encode('utf-8')) > maximum:
        raise ValueError('source_output_exceeds_configured_limit')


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
    'lldp': '<get-lldp-neighbors-information/>',
    'uptime': '<get-system-uptime-information/>',
}


class SSHReader:
    def __init__(self, *, execute=process, binary='ssh', environment=None,
            connect_timeout_seconds=10, linux_timeout_seconds=60,
            junos_timeout_seconds=60, pfsense_timeout_seconds=60,
            linux_max_output_bytes=1048576, pfsense_max_bytes=4194304,
            netconf_execute=None):
        self.execute, self.binary = execute, binary
        self.environment = environment if environment is not None else os.environ
        self.connect_timeout_seconds = connect_timeout_seconds
        self.linux_timeout_seconds = linux_timeout_seconds
        self.junos_timeout_seconds = junos_timeout_seconds
        self.pfsense_timeout_seconds = pfsense_timeout_seconds
        self.linux_max_output_bytes = linux_max_output_bytes
        self.pfsense_max_bytes = pfsense_max_bytes
        # Preserve the lightweight injected executor used by existing tests.
        # Production uses the ordered interactive NETCONF transport.
        self.netconf_execute = (netconf_session if execute is process
            and netconf_execute is None else netconf_execute)

    def argv(self, asset):
        if not asset.address or not asset.ssh_user:
            raise ValueError('ssh_identity_not_configured')
        result = [self.binary, '-o', 'BatchMode=no' if asset.password or asset.password_env else 'BatchMode=yes']
        if asset.known_hosts:
            result += ['-o', 'StrictHostKeyChecking=yes',
                       '-o', 'UserKnownHostsFile=' + asset.known_hosts]
        else:
            # This preserves the former Linux/Junos policy without requiring a
            # new host-key file.  pfSense retains its configured strict file.
            result += ['-o', 'StrictHostKeyChecking=accept-new',
                       '-o', 'UserKnownHostsFile=/dev/null']
        result += ['-o', 'ConnectTimeout=' + str(self.connect_timeout_seconds),
            '-p', str(asset.ssh_port)]
        if asset.private_key:
            result += ['-i', asset.private_key]
        try:
            result += shlex.split(asset.ssh_common_args)
        except ValueError:
            raise ValueError('invalid_ssh_common_arguments') from None
        return result + [asset.ssh_user + '@' + asset.address]

    async def execute_for(self, asset, argv, **options):
        password = asset.password or self.environment.get(asset.password_env, '')
        if not asset.password and not asset.password_env:
            return await self.execute(argv, **options)
        if not password or '\x00' in password:
            raise ValueError('ssh_password_not_configured')
        # The helper contains no secret. No password file, argv, global environment
        # modification, shell expansion of user input or disabled host-key checks.
        with TemporaryDirectory(prefix='nerdush-askpass-') as directory:
            helper = Path(directory) / 'askpass'
            helper.write_text('#!/bin/sh\nprintf \'%s\\n\' "$NERDUSH_SSH_PASSWORD"\n', encoding='utf-8')
            helper.chmod(0o700)
            environment = {**os.environ, 'SSH_ASKPASS':str(helper), 'SSH_ASKPASS_REQUIRE':'force',
                'DISPLAY':'nerdush-askpass', 'NERDUSH_SSH_PASSWORD':password}
            return await self.execute(argv, env=environment, **options)

    async def _netconf_frames(self, asset, argv, hello, rpc, close):
        if self.netconf_execute is None:
            frames = ']]>]]>'.join((hello, rpc, close, ''))
            output = await self.execute_for(asset, argv, data=frames.encode(),
                timeout=self.junos_timeout_seconds)
            _bounded_output(output, self.linux_max_output_bytes)
            return tuple(part.strip() for part in output.split(']]>]]>'))
        options = {'hello':hello, 'rpc':rpc, 'close':close,
            'timeout':self.junos_timeout_seconds,
            'maximum':self.linux_max_output_bytes}
        password = asset.password or self.environment.get(asset.password_env, '')
        if not asset.password and not asset.password_env:
            return await self.netconf_execute(argv, **options)
        if not password or '\x00' in password:
            raise ValueError('ssh_password_not_configured')
        with TemporaryDirectory(prefix='nerdush-askpass-') as directory:
            helper = Path(directory) / 'askpass'
            helper.write_text('#!/bin/sh\nprintf \'%s\\n\' "$NERDUSH_SSH_PASSWORD"\n', encoding='utf-8')
            helper.chmod(0o700)
            environment = {**os.environ, 'SSH_ASKPASS':str(helper),
                'SSH_ASKPASS_REQUIRE':'force', 'DISPLAY':'nerdush-askpass',
                'NERDUSH_SSH_PASSWORD':password}
            return await self.netconf_execute(argv, env=environment, **options)

    async def _read_junos_once(self, asset, section):
        hello = '<hello xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><capabilities><capability>urn:ietf:params:netconf:base:1.0</capability></capabilities></hello>'
        rpc = '<rpc xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" message-id="1">' + JUNOS[section] + '</rpc>'
        close = '<rpc xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" message-id="2"><close-session/></rpc>'
        argv = self.argv(asset)
        frames = await self._netconf_frames(asset,
            argv[:-1] + ['-s', argv[-1], 'netconf'], hello, rpc, close)
        frames = tuple(part.strip() for part in frames if part.strip())
        if len(frames) < 2:
            raise ValueError('netconf_reply_incomplete')
        server_hello, reply = parse_xml(frames[0]), parse_xml(frames[1])
        if (server_hello.tag.rsplit('}',1)[-1] != 'hello'
                or not any(e.tag.rsplit('}',1)[-1] == 'capability' and
                    e.text == 'urn:ietf:params:netconf:base:1.0'
                    for e in server_hello.iter())):
            raise ValueError('netconf_base_1_0_not_negotiated')
        if (reply.tag.rsplit('}',1)[-1] != 'rpc-reply'
                or reply.attrib.get('message-id') != '1'
                or any(e.tag.rsplit('}',1)[-1] == 'rpc-error'
                       for e in reply.iter())):
            raise ValueError('netconf_reply_failed')
        from .junos_projection import _first_text, _parse_chassis_inventory, _parse_interfaces, _parse_lldp_neighbors
        facts = {}
        if section == 'system':
            facts = {key:_first_text(reply,tag) for key,tag in (
                ('ansible_net_hostname','host-name'),('ansible_net_model','hardware-model'),
                ('ansible_net_serialnum','serial-number'),('ansible_net_system','os-name'),('ansible_net_version','os-version'))}
        elif section == 'chassis':
            facts = {'ansible_net_chassis_inventory':_parse_chassis_inventory(reply)}
        elif section == 'interfaces':
            facts = _parse_interfaces(reply)
        elif section == 'lldp':
            facts = {'ansible_net_neighbors':_parse_lldp_neighbors(reply)}
        return {'source': 'netconf-readonly', 'host': asset.name,
            'section': section, 'data': xml_value(reply), 'facts':facts}

    async def read(self, asset, section):
        if asset.platform == 'linux':
            if section not in LINUX:
                raise ValueError('linux_operation_not_registered')
            output = await self.execute_for(asset, self.argv(asset) + ['sh -c ' + shlex.quote('set -e; ' + LINUX[section])], timeout=self.linux_timeout_seconds)
            _bounded_output(output, self.linux_max_output_bytes)
            return {'source': 'openssh-fixed-readonly', 'host': asset.name, 'section': section, 'stdout': output}
        if asset.platform == 'pfsense' and section == 'config':
            output = await self.execute_for(asset, self.argv(asset) + ['cat /conf/config.xml'], timeout=self.pfsense_timeout_seconds)
            _bounded_output(output, self.pfsense_max_bytes)
            # Config contains secrets. Return a structural projection with secrets removed,
            # and retain that same safe source; never expose credential-bearing XML.
            from .pfsense_projection import parse_pfsense_config
            return {'source': 'pfsense-config', 'host': asset.name, 'config': safe_xml(output),
                'projection':parse_pfsense_config(output,source_host=asset.name)}
        if asset.platform == 'junos' and section in JUNOS:
            for attempt in range(2):
                try:
                    return await self._read_junos_once(asset, section)
                except (ValueError, OSError, TimeoutError, UnicodeError):
                    if attempt:
                        raise
        raise ValueError('source_operation_not_supported')


def parse_xml(text):
    if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
        raise ValueError('xml_declarations_forbidden')
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        raise ValueError('invalid_xml_response') from None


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

    async def inventory(self):
        hosts = await self.client.query('hosts', [*HOST_COLUMNS,'display_name','labels','hard_state'])
        services = await self.client.query('services', [*SERVICE_COLUMNS,'display_name','labels','groups','hard_state','check_command'])
        names = [row['name'] for row in hosts]
        if not names or len(set(names)) != len(names) or any(s['host_name'] not in names for s in services):
            raise ValueError('authoritative_inventory_incomplete')
        return {'source':'checkmk_livestatus','hosts':hosts,'services':services}

    async def read(self, section, names):
        if section == 'critical':
            return await self._critical(names)
        if section == 'monitoring_overview':
            return await self._overview(names)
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

    async def _overview(self, names):
        """Fetch the fleet overview with two aggregate, exactly scoped requests."""
        if not names or len(set(names)) != len(names):
            raise ValueError('checkmk_overview_scope_invalid')
        allowed = set(names)
        host_scope = ['name = ' + self.client.safe_value(name) for name in names]
        service_scope = ['host_name = ' + self.client.safe_value(name) for name in names]
        combine = len(names) if len(names) > 1 else None
        hosts, services = await asyncio.gather(
            self.client.query('hosts', HOST_COLUMNS, host_scope, filter_or=combine),
            self.client.query('services', SERVICE_COLUMNS, service_scope,
                              filter_or=combine),
        )
        present = [host['name'] for host in hosts]
        if (len(set(present)) != len(present)
                or any(name not in allowed for name in present)
                or any(service['host_name'] not in set(present)
                       for service in services)):
            raise ValueError('checkmk_overview_identity_mismatch')
        for host in hosts:
            host['state_name'] = {0:'UP',1:'DOWN',2:'UNREACHABLE',3:'PENDING'}.get(
                host['state'], 'UNKNOWN')
        summary = {
            'hosts': len(hosts),
            'services': len(services),
            'host_states': {str(state): sum(host['state'] == state
                                            for host in hosts)
                            for state in range(4)},
            'service_states': {str(state): sum(service['state'] == state
                                               for service in services)
                               for state in range(4)},
        }
        return {
            'source': 'checkmk_livestatus',
            'hosts': hosts,
            'services': services,
            'summary': summary,
            'missing_hosts': sorted(allowed - set(present)),
        }

    async def _critical(self, names):
        """Fetch actionable CRIT rows with two concurrent, exactly scoped requests."""
        allowed = set(names)
        host_scope = ['name = ' + self.client.safe_value(name) for name in names]
        service_scope = ['host_name = ' + self.client.safe_value(name) for name in names]
        combine = len(names) if len(names) > 1 else None
        hosts, services = await asyncio.gather(
            self.client.query('hosts', HOST_COLUMNS,
                ['state != 0', 'state_type = 1', 'acknowledged = 0', 'scheduled_downtime_depth = 0', *host_scope],
                filter_or=combine, limit=100, order_by=['last_state_change desc']),
            self.client.query('services', SERVICE_COLUMNS,
                ['state = 2', 'state_type = 1', 'acknowledged = 0', 'scheduled_downtime_depth = 0', *service_scope],
                filter_or=combine, limit=100, order_by=['last_state_change desc']),
        )
        if any(h['name'] not in allowed for h in hosts) or any(s['host_name'] not in allowed for s in services):
            raise ValueError('checkmk_returned_unrequested_host')
        hosts = [h for h in hosts if h['state'] in (1, 2)]
        services = [s for s in services if s['state'] == 2]
        for host in hosts:
            host['state_name'] = {1:'DOWN', 2:'UNREACHABLE'}.get(host['state'], 'UNKNOWN')
        summary = {'hosts':len(hosts), 'services':len(services),
            'host_states':{str(state):sum(h['state'] == state for h in hosts) for state in range(4)},
            'service_states':{str(state):sum(s['state'] == state for s in services) for state in range(4)}}
        return {'source':'checkmk_livestatus', 'hosts':hosts, 'services':services, 'summary':summary}


class NetworkReader:
    def __init__(self, *, allowed_ports=(22, 80, 443), timeout_seconds=15,
            max_count=3, max_hops=16, connect=asyncio.open_connection,
            execute=process):
        self.ports, self.connect, self.execute = tuple(allowed_ports), connect, execute
        self.timeout_seconds, self.max_count, self.max_hops = timeout_seconds, max_count, max_hops

    async def read(self, asset, operation):
        address = str(ipaddress.ip_address(asset.address))
        if operation == 'ping':
            output = await self.execute(['ping', '-n', '-c', str(self.max_count),
                '-w', str(self.timeout_seconds), address], timeout=self.timeout_seconds)
            return {'source': 'icmp', 'address': address, 'output': output}
        if operation == 'trace':
            output = await self.execute(['traceroute', '-n', '-m', str(self.max_hops),
                '-w', str(self.timeout_seconds), address], timeout=self.timeout_seconds)
            return {'source': 'traceroute', 'address': address, 'output': output}
        if operation != 'ports':
            raise ValueError('network_operation_not_registered')
        results = []
        for port in self.ports:
            try:
                _, writer = await asyncio.wait_for(self.connect(address, port), self.timeout_seconds)
                writer.close()
                await writer.wait_closed()
                status = 'open'
            except ConnectionRefusedError:
                status = 'refused'
            except (TimeoutError, OSError):
                status = 'unreachable'
            results.append({'port': port, 'status': status})
        return {'source': 'tcp-connect', 'address': address, 'ports': results}
