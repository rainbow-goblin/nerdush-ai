from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.base import JsonObject
from nerdush.contracts.intent import ActionRequest, IntentResolution, FollowUp
from nerdush.contracts.policy import OutputPolicy
from nerdush.contracts.understanding import UnderstandingResult
from tests.transport.fixtures import update
from tests.integration.fixtures import application


class ApplicationTests(IsolatedAsyncioTestCase):
    async def test_removed_slash_commands_are_unavailable_without_graph_or_source(self):
        with TemporaryDirectory() as directory:
            h = await application(directory)
            for number, command in enumerate(('/start', '/live_host host-0',
                    '/live_summary', '/infra_query {}', '/system_health',
                    '/system_tools', '/chat_list', '/action_status'), 1):
                item = h.app.telegram.transport.ingest(update(number, command))
                result = await h.app.telegram.transport.process(item.message.request_key)
                self.assertEqual(result.status, 'done')
                self.assertIn('unavailable', result.notice)
            self.assertFalse(h.source.calls)

    async def test_critical_alias_optional_host_uses_fast_path_and_keeps_exact_scope(self):
        with TemporaryDirectory() as directory:
            h=await application(directory)
            item=h.app.telegram.transport.ingest(update(text='/live_crit host-1'))
            result=await h.app.telegram.transport.process(item.message.request_key)
            self.assertEqual(result.status,'done')
            self.assertIsNone(result.request)
            self.assertIsNone(result.receipt)
            self.assertIn('host-1', h.source.calls[0][2][-1])
            self.assertNotIn('|', result.notice)
            self.assertEqual(len(h.source.calls),2)
            self.assertTrue(all(filters[-1] in ('name = host-1', 'host_name = host-1')
                                for _,_,filters,_ in h.source.calls))

    async def test_fleet_critical_alias_uses_two_livestatus_requests_and_no_attachment(self):
        with TemporaryDirectory() as directory:
            h=await application(directory,count=31)
            item=h.app.telegram.transport.ingest(update(text='/live_crit'))
            result=await h.app.telegram.transport.process(item.message.request_key)
            self.assertEqual(result.status,'done')
            self.assertIsNone(result.request)
            self.assertIsNone(result.receipt)
            self.assertEqual(len(h.source.calls),2)
            self.assertIn('Critical Check_MK problems',result.notice)
            self.assertIn('Services (0)',result.notice)
            self.assertIn('Hosts (0)',result.notice)
            self.assertNotIn('Sources:',result.notice)
            self.assertNotIn('|',result.notice)
            await h.app.telegram.transport.flush_notice()
            self.assertEqual(len(h.api.sends),1)
            self.assertIsNone(h.api.sends[0][1].data)

    async def test_complete_fleet_31_records_and_no_collection_limits(self):
        with TemporaryDirectory() as directory:
            h = await application(directory, count=31)
            class Meaning:
                async def understand(self, turn, memory, **kwargs):
                    return UnderstandingResult(analysis=None, adaptive_used=False, intent=IntentResolution(turn_id=turn.turn_id, scope=turn.scope,
                        input_digest=turn.fingerprint(), source='explicit', follow_up=FollowUp(mode='standalone'), status='resolved', kind='action',
                        objective=turn.user_text, confidence=1.0, targets=(h.domain.fleet,), output=OutputPolicy(language='en'),
                        actions=(ActionRequest(action_id='monitoring.fleet_resources', arguments=JsonObject.from_value('infrastructure.empty/v1', {})),)))
            h.app.lifecycle._ports.understanding.understanding = Meaning()
            item = h.app.telegram.transport.ingest(update(text='Show fleet resources'))
            result = await h.app.telegram.transport.process(item.message.request_key)
            self.assertEqual((result.status, result.notice), ('done', None), result)
            text = result.receipt.canonical.assistant_text
            self.assertIn('Records: 31', text)
            self.assertIn('host-30', text)
            self.assertEqual(len(h.source.calls), 62)
            self.assertFalse(any(kwargs.get('limit') for _, _, _, kwargs in h.source.calls))

    async def test_hello_is_fast_and_reports_runtime_readiness(self):
        with TemporaryDirectory() as directory:
            h = await application(directory)
            item = h.app.telegram.transport.ingest(update(text='/hello', language='ru'))
            result = await h.app.telegram.transport.process(item.message.request_key)
            self.assertEqual(result.status, 'done')
            self.assertIsNone(result.request)
            self.assertIsNone(result.receipt)
            self.assertIn('Nerdush AI V2 работает', result.notice)
            self.assertIn('Redis доступен', result.notice)
            self.assertIn('NLP скомпилирован и готов', result.notice)
            self.assertFalse(h.source.calls)
            self.assertFalse(h.app.telegram.transport.timings.recent(item.message.thread_id, 1))
