from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from pathlib import Path

from nerdush.app.providers import load_providers
from nerdush.app.configuration import read_configuration, read_inventory
from nerdush.storage.redis import RedisBackends
from nerdush.models.embeddings import HTTPEmbeddings
from nerdush.models.providers import ProviderConnection
from nerdush.contracts.knowledge import EmbeddingProfile
from nerdush.contracts.policy import OutputPolicy
from nerdush.capabilities.infrastructure.discovery import _snapshot_asset
from nerdush.capabilities.infrastructure.protocols import Asset
from tests.integration.fixtures import ROOT, application
from tests.integration.test_parity import Meaning
from tests.integration.test_providers import HTTP
from tests.transport.fixtures import update
from tests.config_support import relocated_configuration


class ConfigurationTests(TestCase):
    def test_inventory_credentials_are_never_persisted_in_topology_snapshots(self):
        asset = Asset('fixture', address='192.0.2.1', platform='linux',
            ssh_user='operator', private_key='/private/key',
            password='fixture-password', ssh_common_args='-o IdentityAgent=/private/socket')
        persisted = _snapshot_asset(asset)
        self.assertEqual(persisted['name'], 'fixture')
        self.assertNotIn('password', persisted)
        self.assertNotIn('private_key', persisted)
        self.assertNotIn('ssh_common_args', persisted)

    def test_existing_ansible_inventory_vault_and_ssh_policy_are_resolved(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = relocated_configuration(root, create_inputs=True)
            (root / 'vault-vars.yml').write_text(
                'ansible_password: fixture-password\n', encoding='utf-8')
            configured = read_configuration(path)
            assets = read_inventory(root / 'ansible-hosts',
                configured.values['topology'], environment=environment)
            self.assertEqual(len(assets), 1)
            self.assertEqual(assets[0].password, 'fixture-password')
            self.assertIn('PubkeyAcceptedAlgorithms=+ssh-rsa',
                          assets[0].ssh_common_args)
            self.assertNotIn('fixture-password', repr(assets[0]))

    def test_current_provider_order_and_e2_e3_e4_stay_explicit(self):
        env={key:'fixture-key' for key in ('OPENAI_API_KEY','FIREWORKS_API_KEY','GEMINI_API_KEY')}
        configured=read_configuration(ROOT/'sources/config.yml')
        providers,profiles,classifier=load_providers(configured.values['llm'],environment=env,http=HTTP({}))
        self.assertEqual([candidate.candidate_id for candidate in classifier.candidates],
                         ['openai_gpt56_sol', 'gemini_31_pro'])
        self.assertEqual(classifier.comparison_candidates, ())
        self.assertEqual(classifier.comparison_max_pending, 1)
        self.assertEqual(classifier.context.history_turns, 3)
        self.assertEqual(classifier.context.assistant_text_limit_chars, 512)
        self.assertTrue(classifier.semantic_cache_enabled)
        self.assertEqual(classifier.semantic_cache.minimum_similarity, 0.965)
        self.assertEqual(classifier.semantic_cache.max_entries_per_signature, 256)
        self.assertTrue(classifier.semantic_cache.verification_enabled)
        self.assertEqual([p.consultation_level for p in profiles if p.consultation_level],['E2','E3','E4'])
        for p in profiles:
            self.assertTrue(all(c.provider_id in providers for c in p.candidates))
            self.assertTrue(all(c.attempts==1 for c in p.candidates))
        with self.assertRaises(ValueError):
            load_providers(configured.values['llm'],environment={})

    def test_telegram_worker_concurrency_is_explicit_and_bounded(self):
        configured = read_configuration(ROOT / 'sources/config.yml')
        self.assertEqual(configured.telegram['worker_concurrency'], 2)

    def test_redis_roles_use_the_existing_databases_and_hiredis(self):
        configured=read_configuration(ROOT/'sources/config.yml')
        backends=RedisBackends.from_config(configured.values['redis'])
        self.assertEqual([item.client.connection_pool.connection_kwargs['db'] for item in
            (backends.runtime,backends.session,backends.memory,backends.vector,backends.checkpoint)],
            [1,2,3,0,0])
        import redis.utils
        self.assertTrue(redis.utils.HIREDIS_AVAILABLE)


class RuntimeIntegrationTests(IsolatedAsyncioTestCase):
    async def test_receipt_recovery_after_lost_transport_ack_avoids_reexecution(self):
        with TemporaryDirectory() as directory:
            h=await application(directory)
            t=h.app.telegram.transport
            h.app.lifecycle._ports.understanding.understanding = Meaning(
                h.domain.hosts[0], 'monitoring.host_state',
                OutputPolicy(language='en'))
            item=t.ingest(update(text='Assess host-0'))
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
            h.app.lifecycle._ports.understanding.understanding = Meaning(
                h.domain.hosts[0], 'monitoring.host_state',
                OutputPolicy(language='en'))
            item=h.app.telegram.transport.ingest(update(text='Assess host-0'))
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
