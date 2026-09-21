import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from nerdush.capabilities.infrastructure.livestatus import LivestatusClient, LivestatusError
from nerdush.capabilities.infrastructure.protocols import CheckmkReader
from nerdush.capabilities.infrastructure.snmp import SnmpInterfaceService, TopologySettings, IF_NAME_OID, _COUNTERS
import nerdush.capabilities.infrastructure.snmp as snmp


class LivestatusWireTests(IsolatedAsyncioTestCase):
    @staticmethod
    def socat_fixture(directory):
        """Small socat-compatible bridge for environments without the binary."""
        binary = Path(directory) / 'socat-fixture'
        binary.write_text(
            """#!/usr/bin/env python3
import socket
import sys

target = next(arg for arg in sys.argv[1:] if arg.startswith('UNIX-CONNECT:'))
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
    connection.connect(target.split(':', 1)[1])
    connection.sendall(sys.stdin.buffer.read())
    connection.shutdown(socket.SHUT_WR)
    while chunk := connection.recv(65536):
        sys.stdout.buffer.write(chunk)
""",
            encoding='utf-8')
        binary.chmod(0o755)
        return str(binary)

    async def server(self, handler, path):
        try:
            return await asyncio.start_unix_server(handler,path)
        except PermissionError:
            if os.environ.get('CI'):
                raise  # Mandatory real local-socket protocol check in GitHub CI.
            self.skipTest('This execution sandbox forbids AF_UNIX socket creation; mandatory in CI.')

    async def test_unix_socket_framing_and_full_301_rows(self):
        with TemporaryDirectory() as directory:
            path=str(Path(directory)/'live')
            captured=[]
            async def handler(reader,writer):
                captured.append((await reader.readuntil(b'\n\n')).decode())
                body=json.dumps([['host-'+str(i),0] for i in range(301)]).encode()
                writer.write(f'200 {len(body):11d}\n'.encode()+body)
                await writer.drain();writer.close();await writer.wait_closed()
            server=await self.server(handler,path)
            async with server:
                rows=await LivestatusClient(path,
                    socat_binary=self.socat_fixture(directory)).query(
                        'hosts',['name','state'])
            self.assertEqual(len(rows),301)
            self.assertEqual(rows[-1]['name'],'host-300')
            self.assertIn('GET hosts',captured[0])
            self.assertNotIn('Limit:',captured[0])
            for table,columns,filters in [('hosts\nCOMMAND restart',['name'],[]),('hosts',['name'],['name = a\nCOMMAND x'])]:
                with self.assertRaises(ValueError):await LivestatusClient(path).query(table,columns,filters)

    async def test_incomplete_body_is_not_empty_success(self):
        with TemporaryDirectory() as directory:
            path=str(Path(directory)/'live')
            async def handler(reader,writer):
                await reader.readuntil(b'\n\n')
                writer.write(b'200          20\n[]');await writer.drain();writer.close();await writer.wait_closed()
            server=await self.server(handler,path)
            async with server:
                with self.assertRaises(LivestatusError):
                    await LivestatusClient(path,
                        socat_binary=self.socat_fixture(directory)).query(
                            'hosts',['name'])

    async def test_socat_failure_is_reported(self):
        with TemporaryDirectory() as directory:
            binary=Path(directory)/'broken-socat'
            binary.write_text(
                "#!/bin/sh\necho 'connection refused' >&2\nexit 17\n",
                encoding='utf-8')
            binary.chmod(0o755)
            with self.assertRaisesRegex(
                    LivestatusError,
                    'socat exited with status 17: connection refused'):
                await LivestatusClient('/unused',socat_binary=str(binary)).query(
                    'hosts',['name'])

    async def test_monitoring_overview_uses_two_aggregate_queries_and_isolates_missing_hosts(self):
        class Client:
            def __init__(self):
                self.calls = []

            @staticmethod
            def safe_value(value):
                return value

            async def query(self, table, columns, filters, **options):
                self.calls.append((table, tuple(filters), options))
                if table == 'hosts':
                    row = {column: 0 for column in columns}
                    row.update({'name':'node1','state':0,'groups':[],
                                'plugin_output':'UP'})
                    return [row]
                warn = {column: 0 for column in columns}
                warn.update({'host_name':'node1','description':'Disk',
                             'state':1,'plugin_output':'WARN'})
                critical = {column: 0 for column in columns}
                critical.update({'host_name':'node1','description':'Memory',
                                 'state':2,'plugin_output':'CRIT'})
                return [warn, critical]

        client = Client()
        value = await CheckmkReader(client).read(
            'monitoring_overview', ('node1', 'retired-host'))
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(all(call[2] == {'filter_or': 2}
                            for call in client.calls))
        self.assertEqual(value['missing_hosts'], ['retired-host'])
        self.assertEqual(value['summary']['service_states']['1'], 1)
        self.assertEqual(value['summary']['service_states']['2'], 1)


class SNMPTests(IsolatedAsyncioTestCase):
    async def test_complete_walk_and_bounded_batches_have_no_interface_cap(self):
        count=[0];sizes=[]
        async def next_cmd(*args,**kwargs):
            count[0]+=1
            oid=IF_NAME_OID+'.'+str(count[0]) if count[0]<=301 else '1.3.6.2.1'
            return None,0,0,[(oid,'interface-'+str(count[0]))]
        async def get(engine,target,settings,bindings):
            sizes.append(len(bindings));return [1]*len(bindings)
        service=SnmpInterfaceService(TopologySettings(snmp_community='fixture'))
        with patch.object(snmp,'next_cmd',next_cmd),patch.object(snmp,'_get',get):
            rows=await service._collect_interfaces(None,None)
        self.assertEqual(len(rows),301)
        self.assertEqual(rows[-1]['name'],'interface-301')
        self.assertLessEqual(max(sizes),10*len(_COUNTERS))

    async def test_nonadvancing_walk_and_short_counter_reply_fail(self):
        async def loop(*args,**kwargs):return None,0,0,[(IF_NAME_OID+'.1','a')]
        service=SnmpInterfaceService(TopologySettings(snmp_community='fixture'))
        with patch.object(snmp,'next_cmd',loop):
            with self.assertRaises(ValueError):await service._walk_if_names(None,None)
        async def names(*args):return {1:'a'}
        async def short(*args):return [1]
        with patch.object(service,'_walk_if_names',names),patch.object(snmp,'_get',short):
            with self.assertRaises(ValueError):await service._collect_interfaces(None,None)
