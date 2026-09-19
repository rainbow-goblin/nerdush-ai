import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase

from nerdush.app.providers import load_providers
from nerdush.models.embeddings import HTTPEmbeddings
from nerdush.models.providers import ProviderConnection
from nerdush.contracts.knowledge import EmbeddingProfile
from tests.integration.fixtures import ROOT, application
from tests.integration.test_providers import HTTP
from tests.transport.fixtures import update


class ConfigurationTests(TestCase):
    def test_current_provider_order_and_e2_e3_e4_stay_explicit(self):
        env={key:'fixture-key' for key in ('OPENAI_API_KEY','FIREWORKS_API_KEY','GEMINI_API_KEY')}
        providers,profiles,classifier=load_providers(ROOT/'config/v2/providers.json',environment=env,http=HTTP({}))
        self.assertEqual(classifier[0].model_id,'gpt-5.6-luna')
        self.assertEqual(classifier[1].model_id,'accounts/fireworks/models/deepseek-v4p1-flash')
        self.assertEqual([p.consultation_level for p in profiles if p.consultation_level],['E2','E3','E4'])
        for p in profiles:
            self.assertTrue(all(c.provider_id in providers for c in p.candidates))
            self.assertTrue(all(c.attempts==1 for c in p.candidates))
        with self.assertRaises(ValueError):
            load_providers(ROOT/'config/v2/providers.json',environment={})


class RuntimeIntegrationTests(IsolatedAsyncioTestCase):
    async def test_receipt_recovery_after_lost_transport_ack_avoids_reexecution(self):
        with TemporaryDirectory() as directory:
            h=await application(directory)
            t=h.app.telegram.transport
            item=t.ingest(update(text='/live_host host-0'))
            original=t._finish
            def fail_after_commit(admission,**changes):
                if changes.get('receipt'):
                    raise OSError('lost local acknowledgement')
                return original(admission,**changes)
            t._finish=fail_after_commit
            try:
                await t.process(item.message.request_key)
            except OSError:
                pass
            restarted=await application(directory)
            report=await restarted.app.recover()
            self.assertEqual(report[0]['status'],'done')
            self.assertTrue(report[0]['receipt'])
            self.assertFalse(restarted.source.calls)

    async def test_revoked_identity_is_denied_before_collection(self):
        with TemporaryDirectory() as directory:
            h=await application(directory)
            h.app.authority.revoked.add('telegram:user:7')
            item=h.app.telegram.transport.ingest(update(text='/live_host host-0'))
            result=await h.app.telegram.transport.process(item.message.request_key)
            self.assertFalse(h.source.calls)
            self.assertEqual(result.state.plan.decision,'denied')

    async def test_embeddings_validate_identity_order_and_dimension(self):
        profile=EmbeddingProfile(profile_id='space',revision='1',dimensions=2)
        http=HTTP({'data':[{'index':1,'embedding':[0,1]},{'index':0,'embedding':[1,0]}]})
        client=HTTPEmbeddings(ProviderConnection('fireworks','fireworks','https://example.test','secret'),
            profile=profile,model='embedding-model',http=http)
        self.assertEqual(await client.embed(profile,('a','b')),((1.0,0.0),(0.0,1.0)))
        with self.assertRaises(ValueError):
            await client.embed(profile.model_copy(update={'revision':'2'}),('a','b'))
        http.value={'data':[{'index':0,'embedding':[1]}]}
        with self.assertRaises(ValueError):await client.embed(profile,('a',))
