import json
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase

from nerdush.capabilities.infrastructure.protocols import (
    Asset, SSHReader, CheckmkReader, netconf_session, safe_xml,
)
from nerdush.capabilities.infrastructure.inventory import hardware_rows
from nerdush.capabilities.infrastructure.catalog import project
from nerdush.contracts.base import JsonObject
from nerdush.contracts.intent import ActionRequest, IntentResolution, FollowUp
from nerdush.contracts.policy import OutputPolicy
from nerdush.contracts.understanding import UnderstandingResult
from tests.contracts.fixtures import NOW
from tests.integration.fixtures import application, Checkmk
from tests.transport.fixtures import update


class DomainTests(IsolatedAsyncioTestCase):
    async def test_all_six_actions_execute_with_full_typed_sources(self):
        cases=(('host_status',{'host':'host-0'}), ('host_logs_today',{'host':'host-0'}),
               ('compare_hosts',{'host_a':'host-0','host_b':'host-1'}), ('fleet_resources',{}),
               ('monitoring_summary',{}), ('host_group_report',{'selector':'fleet:all'}))
        for action,args in cases:
            with self.subTest(action=action), TemporaryDirectory() as directory:
                h=await application(directory)
                async def execute(argv, **options):
                    return '\n'.join(json.dumps({'MESSAGE':'event '+str(n)}) for n in range(301))
                h.domain.ssh=SSHReader(execute=execute)
                spec=h.app.catalog.lookup('actions','monitoring.'+action)
                targets=tuple(t for t in h.domain.hosts if t.canonical_name in args.values()) or (h.domain.fleet,)
                class Meaning:
                    async def understand(self,turn,memory,**kwargs):
                        return UnderstandingResult(analysis=None,adaptive_used=False,intent=IntentResolution(
                            turn_id=turn.turn_id,scope=turn.scope,input_digest=turn.fingerprint(),source='explicit',
                            status='resolved',kind='action',objective=turn.user_text,confidence=1.0,targets=targets,
                            actions=(ActionRequest(action_id=spec.action_id,arguments=JsonObject.from_value(spec.input_schema,args)),),
                            follow_up=FollowUp(mode='standalone'),output=OutputPolicy(language='en')))
                h.app.lifecycle._ports.understanding.understanding=Meaning()
                item=h.app.telegram.transport.ingest(update(text='action fixture '+action))
                result=await h.app.telegram.transport.process(item.message.request_key)
                self.assertEqual(result.status,'done')
                self.assertIsNotNone(result.receipt)
                self.assertEqual(result.state.execution.status,'completed',result.state.execution.problems)
                self.assertTrue(result.state.execution.context.live.complete)
                if action=='host_logs_today':
                    self.assertIn('event 300',result.receipt.canonical.assistant_text)
                    self.assertIn('Records: 301',result.receipt.canonical.assistant_text)
                if action=='compare_hosts':
                    self.assertIn('40.0 percent',result.receipt.canonical.assistant_text)
                    self.assertIn('10000.0 bytes',result.receipt.canonical.assistant_text)

    async def test_missing_host_cannot_be_replaced_by_another_hosts_data(self):
        source=Checkmk()
        original=source.query
        async def wrong(*args,**kwargs):
            rows=await original(*args,**kwargs)
            if args[0]=='hosts':rows[0]['name']='wrong'
            return rows
        source.query=wrong
        with self.assertRaisesRegex(ValueError,'identity'):
            await CheckmkReader(source).read('status',('host-0',))

    async def test_verified_state_and_units_use_original_extractors(self):
        raw=await CheckmkReader(Checkmk()).read('status',('host-0',))
        self.assertEqual(project(raw,'status')[0]['fields']['checkmk.host.state']['value'],'UP')
        fields=project(raw,'memory')[0]['fields']
        self.assertEqual(next(v for k,v in fields.items() if 'mem_total' in k)['value'],10000.0)

    async def test_ssh_uses_only_registered_commands_and_retains_complete_bytes(self):
        calls=[]
        async def execute(argv,**options):
            calls.append((argv,options));return 'x'*300000
        reader=SSHReader(execute=execute)
        asset=Asset('host',platform='linux',address='192.0.2.2',ssh_user='reader',known_hosts='/fixture/known_hosts')
        result=await reader.read(asset,'system')
        self.assertEqual(len(result['stdout']),300000)
        self.assertIn('StrictHostKeyChecking=yes',calls[0][0])
        with self.assertRaises(ValueError):await reader.read(asset,'reboot')
        with self.assertRaises(ValueError):Asset('host;reboot')
        self.assertEqual(len(calls),1)

    async def test_netconf_rejects_error_reply_and_unregistered_rpc(self):
        async def execute(argv,**kwargs):
            return '<hello/>]]>]]><rpc-reply message-id="1"><rpc-error><error-message>failed</error-message></rpc-error></rpc-reply>]]>]]>'
        reader=SSHReader(execute=execute)
        asset=Asset('switch',platform='junos',address='192.0.2.3',ssh_user='reader',known_hosts='/fixture/known_hosts')
        with self.assertRaises(ValueError):await reader.read(asset,'interfaces')
        with self.assertRaises(ValueError):await reader.read(asset,'commit')

    async def test_netconf_validates_hello_and_preserves_repeated_interface_payload(self):
        calls=[]
        hello='<hello><capabilities><capability>urn:ietf:params:netconf:base:1.0</capability></capabilities></hello>'
        reply='<rpc-reply message-id="1"><interface unit="bytes">a</interface><interface>b</interface><prv>credential</prv></rpc-reply>'
        async def execute(argv,**kwargs):
            calls.append((argv,kwargs));return hello+']]>]]>'+reply+']]>]]>'
        asset=Asset('switch',platform='junos',address='192.0.2.3',ssh_user='reader',known_hosts='/fixture/known_hosts')
        result=await SSHReader(execute=execute).read(asset,'interfaces')
        self.assertEqual(len(result['data']['children']),3)
        self.assertEqual(result['data']['children'][0]['value']['attributes'],{'unit':'bytes'})
        self.assertNotIn('credential',str(result))
        self.assertIn(b'<get-interface-information>',calls[0][1]['data'])
        self.assertNotIn(b'<edit-config>',calls[0][1]['data'])

    async def test_netconf_transport_orders_hello_rpc_and_close(self):
        program = r'''
import sys

end = b']]>]]>'

def receive():
    value = bytearray()
    while end not in value:
        chunk = sys.stdin.buffer.read(1)
        if not chunk:
            raise SystemExit(2)
        value.extend(chunk)
    return bytes(value[:-len(end)])

if b'<hello' not in receive():
    raise SystemExit(3)
sys.stdout.buffer.write(b'<hello><capabilities><capability>urn:ietf:params:netconf:base:1.0</capability></capabilities></hello>' + end)
sys.stdout.buffer.flush()
if b'message-id="1"' not in receive():
    raise SystemExit(4)
sys.stdout.buffer.write(b'<rpc-reply message-id="1"><ok/></rpc-reply>' + end)
sys.stdout.buffer.flush()
if b'<close-session' not in receive():
    raise SystemExit(5)
sys.stdout.buffer.write(b'<rpc-reply message-id="2">')
sys.stdout.buffer.flush()
'''
        result = await netconf_session([sys.executable, '-c', program],
            hello='<hello/>', rpc='<rpc message-id="1"><get/></rpc>',
            close='<rpc message-id="2"><close-session/></rpc>', timeout=5,
            maximum=65536)
        self.assertEqual(len(result), 2)
        self.assertIn('message-id="1"', result[1])

    async def test_netconf_retries_one_truncated_session(self):
        calls = []
        hello = '<hello><capabilities><capability>urn:ietf:params:netconf:base:1.0</capability></capabilities></hello>'
        reply = '<rpc-reply message-id="1"><system-information/></rpc-reply>'
        close = '<rpc-reply message-id="2"><ok/></rpc-reply>'

        async def exchange(argv, **options):
            calls.append((argv, options))
            if len(calls) == 1:
                raise ValueError('netconf_frame_incomplete')
            return hello, reply, close

        asset = Asset('switch', platform='junos', address='192.0.2.3',
            ssh_user='reader', known_hosts='/fixture/known_hosts')
        result = await SSHReader(netconf_execute=exchange).read(asset, 'system')
        self.assertEqual(result['host'], 'switch')
        self.assertEqual(len(calls), 2)

    async def test_netconf_invalid_xml_is_a_sanitized_source_failure(self):
        async def exchange(argv, **options):
            return ('<hello><capabilities>', '<rpc-reply message-id="1"/>',
                '<rpc-reply message-id="2"/>')

        asset = Asset('switch', platform='junos', address='192.0.2.3',
            ssh_user='reader', known_hosts='/fixture/known_hosts')
        with self.assertRaisesRegex(ValueError, 'invalid_xml_response'):
            await SSHReader(netconf_execute=exchange).read(asset, 'system')


class InventoryTests(TestCase):
    def test_hardware_preserves_columns_and_unknown_virtualization(self):
        facts=json.dumps({'ansible_processor_cores':8,'ansible_memtotal_mb':65536,'ansible_product_name':'server','password':'private'})
        assets=(Asset('physical',hardware=facts,observed_at=NOW.isoformat()),)
        result,observed=hardware_rows(assets)
        self.assertEqual(result['rows'][0]['processor_cores'],8)
        self.assertIsNone(result['rows'][0]['physical'])
        self.assertEqual(observed,NOW)
        self.assertNotIn('private',str(result))
        with self.assertRaises(ValueError):hardware_rows((Asset('undated'),))

    def test_pfsense_repeated_nodes_preserved_and_secrets_redacted(self):
        value=safe_xml('<config><interface>a</interface><interface>b</interface><password>secret</password></config>')
        self.assertEqual(len(value),3)
        self.assertNotIn('secret',str(value))
        for tag in ('prv','psk','shared-key','key','otp_seed'):
            self.assertNotIn('credential',str(safe_xml(f'<config><{tag}>credential</{tag}></config>')))
        with self.assertRaises(ValueError):safe_xml('<!DOCTYPE a [<!ENTITY x "bad">]><a>&x;</a>')
