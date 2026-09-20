import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import shutil
import socket
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from nerdush.app.__main__ import main_async
from nerdush.app.configuration import read_configuration
from nerdush.app.ownership import application_ownership
from nerdush.app.readiness import preflight, verify_connections
from nerdush.capabilities.infrastructure.protocols import Asset, CheckmkReader
from nerdush.contracts.base import canonical_json
from nerdush.transport.telegram.wire import BotAPI
from tests.integration.fixtures import ROOT
from tests.transport.fixtures import policy


def configured(root):
    config = root / 'config'
    shutil.copytree(ROOT / 'config/v2', config)
    (root / 'telegram.json').write_text(policy().canonical_json())
    (root / 'inventory.json').write_text(canonical_json({'tenant_id': 'test-tenant',
        'assets': [asdict(Asset('host'))]}))
    value = {'schema_id': 'nerdush.application/v1', 'redis': {'url_env': 'NERDUSH_REDIS_URL', 'namespace': 'nerdush:test:fixture', 'socket_timeout_seconds': 5, 'connect_timeout_seconds': 2, 'transaction_attempts': 16}, 'directory': str(root / 'state'),
        'config_root': str(config), 'model_dir': str(root / 'models'),
        'inventory_file': str(root / 'inventory.json'), 'telegram_file': str(root / 'telegram.json'),
        'telegram_token_env': 'FIXTURE_TOKEN', 'livestatus_socket': str(root / 'live')}
    path = root / 'application.json'
    path.write_text(canonical_json(value))
    models = root / 'models'
    models.mkdir()
    (models / 'resources.json').write_text('{}')
    for language in ('en', 'es', 'he', 'pt', 'ru'):
        (models / language).mkdir()
    environment = {key: 'fixture-secret' for key in ('OPENAI_API_KEY', 'FIREWORKS_API_KEY', 'GEMINI_API_KEY')}
    environment['FIXTURE_TOKEN'] = '99:fixture_secret'
    environment['NERDUSH_REDIS_URL'] = 'redis://127.0.0.1:6379/0'
    return path, value, environment


def inspect(path, environment, **kwargs):
    return preflight(path, environment=environment, which=lambda _: '/fixture/bin',
        version=lambda name: '1.14.0' if name == 'stanza' else '2.19.13', **kwargs)


class ConfigurationTests(TestCase):
    def test_state_overlap_and_symlink_alias_are_rejected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = configured(root)
            for location in (root, root / 'config', root / 'models' / 'state'):
                path.write_text(canonical_json({**value, 'directory': str(location)}))
                with self.subTest(location=location), self.assertRaisesRegex(ValueError, 'overlaps'):
                    read_configuration(path)
            (root / 'alias').symlink_to(root / 'config', target_is_directory=True)
            path.write_text(canonical_json({**value, 'directory': str(root / 'alias')}))
            with self.assertRaisesRegex(ValueError, 'overlaps'):
                read_configuration(path)

    def test_duplicate_inventory_and_empty_allowlist_fail_closed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, _ = configured(root)
            (root / 'inventory.json').write_text(canonical_json({'tenant_id': 'test-tenant',
                'assets': [{'name': 'host'}, {'name': 'host'}]}))
            with self.assertRaisesRegex(ValueError, 'duplicate_inventory'):
                read_configuration(path)
            (root / 'telegram.json').write_text(policy(allowed_user_ids=()).canonical_json())
            with self.assertRaisesRegex(ValueError, 'authorization'):
                read_configuration(path)

    def test_missing_credentials_are_reported_without_secret_values_or_state(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = configured(root)
            environment.pop('OPENAI_API_KEY')
            with patch('redis.Redis.execute_command', side_effect=AssertionError('must not open stores')):
                report = inspect(path, environment)
            checks = {c['check']: c['status'] for c in report['checks']}
            self.assertEqual(checks['policies_and_model_credentials'], 'failed')
            self.assertEqual(checks['livestatus_socket'], 'failed')
            self.assertFalse(report['deployment_accepted'])
            self.assertNotIn('fixture_secret', canonical_json(report))
            self.assertNotIn('fixture-secret', canonical_json(report))
            self.assertFalse((root / 'state').exists())

    def test_ssh_credentials_must_be_explicit_and_files_mounted(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = configured(root)
            asset = Asset('host', platform='linux', address='192.0.2.1', ssh_user='reader',
                known_hosts=str(root / 'known_hosts'), password_env='HOST_PASSWORD')
            (root / 'inventory.json').write_text(canonical_json({'tenant_id': 'test-tenant', 'assets': [asdict(asset)]}))
            report = inspect(path, environment)
            self.assertIn({'check': 'ssh_identity:host', 'status': 'failed'}, report['checks'])
            (root / 'known_hosts').write_text('192.0.2.1 fixture-test-public-host-key')
            environment['HOST_PASSWORD'] = 'private-password'
            report = inspect(path, environment)
            self.assertIn({'check': 'ssh_identity:host', 'status': 'passed'}, report['checks'])
            self.assertNotIn('private-password', canonical_json(report))

    def test_successful_preflight_never_opens_store_or_connects(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = configured(root)
            try:
                listener = socket.socket(socket.AF_UNIX)
            except PermissionError:
                self.skipTest('local environment denies AF_UNIX sockets')
            with listener:
                listener.bind(str(root / 'live'))
                with patch('redis.Redis.execute_command', side_effect=AssertionError('storage forbidden')), \
                        patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')):
                    report = inspect(path, environment)
                self.assertEqual(report['status'], 'passed', report)
                self.assertFalse((root / 'state').exists())
                self.assertFalse(report['live_sources_verified'])

    def test_bad_configuration_and_missing_model_do_not_claim_readiness(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = configured(root)
            (root / 'models/resources.json').unlink()
            report = inspect(path, environment)
            self.assertIn({'check': 'stanza_provisioned', 'status': 'failed'}, report['checks'])
            path.write_text('{"secret":"never-print-this",broken')
            report = inspect(path, environment)
            self.assertEqual(report['status'], 'failed')
            self.assertNotIn('never-print-this', canonical_json(report))


class OwnershipTests(IsolatedAsyncioTestCase):
    async def test_shared_compiled_directory_is_locked_before_construction(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = configured(root)
            compiled = root / 'nlp/compiled'
            path.write_text(canonical_json({**value, 'compiled_directory': str(compiled)}))
            with application_ownership(compiled):
                with patch('nerdush.app.__main__.load_application', new=AsyncMock()) as loader:
                    with self.assertRaises(BlockingIOError):
                        await main_async(SimpleNamespace(command='check', config=path))
                    loader.assert_not_awaited()

    async def test_locked_state_uses_the_same_configuration_snapshot(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = configured(root)
            seen = []
            async def construct(path, *, environment, configuration):
                # A concurrent operator edit must not redirect this construction
                # to a different, unlocked state directory.
                path.write_text(canonical_json({**value, 'directory': str(root / 'different-state')}))
                seen.append(configuration.values['directory'])
                return SimpleNamespace(catalog=SimpleNamespace(fingerprint='fixture-catalog'))
            with patch('nerdush.app.__main__.load_application', new=construct), patch('builtins.print'):
                await main_async(SimpleNamespace(command='check', config=path))
            self.assertEqual(seen, [str(root / 'state')])
            self.assertFalse((root / 'different-state').exists())

    async def test_second_check_is_rejected_before_runtime_construction(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, _ = configured(root)
            with application_ownership(root / 'state'):
                with patch('nerdush.app.__main__.load_application', new=AsyncMock()) as loader:
                    with self.assertRaises(BlockingIOError):
                        await main_async(SimpleNamespace(command='check', config=path))
                    loader.assert_not_awaited()
            with application_ownership(root / 'state'):
                pass  # ownership is released even after the failed second check

    async def test_failed_preflight_exits_nonzero_without_loading_application(self):
        with TemporaryDirectory() as directory:
            with patch('nerdush.app.__main__.load_application', new=AsyncMock()) as loader, \
                    patch('builtins.print'):
                with self.assertRaises(SystemExit) as caught:
                    await main_async(SimpleNamespace(command='preflight', config=Path(directory) / 'absent'))
                self.assertEqual(caught.exception.code, 1)
                loader.assert_not_awaited()


class ConnectionTests(IsolatedAsyncioTestCase):
    async def test_reads_full_authority_and_bot_metadata_without_polling_or_store(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = configured(root)
            calls = []
            class Source:
                async def query(self, table, columns):
                    calls.append(table)
                    return [{'name': 'host'}] if table == 'hosts' else [{'host_name': 'host'}]
            wire = []
            def exchange(method, body, content_type):
                wire.append(method)
                result = {'id': 99, 'is_bot': True, 'username': policy().bot_username} if method == 'getMe' else {'url': ''}
                return 200, json.dumps({'ok': True, 'result': result}).encode()
            api = BotAPI(token=environment['FIXTURE_TOKEN'], policy=policy(), exchange=exchange)
            with patch('redis.Redis.execute_command', side_effect=AssertionError('storage forbidden')):
                result = await verify_connections(path, environment=environment, checkmk=CheckmkReader(Source()), api=api, storage=SimpleNamespace(verify=lambda: None))
            self.assertEqual(result['status'], 'passed')
            self.assertEqual(calls, ['hosts', 'services'])
            self.assertEqual(wire, ['getMe', 'getWebhookInfo'])
            self.assertFalse(result['telegram_delivery_verified'])
            self.assertFalse(result['deployment_accepted'])
            self.assertFalse((root / 'state').exists())

    async def test_connection_errors_are_sanitized_and_attempted_once(self):
        with TemporaryDirectory() as directory:
            path, _, environment = configured(Path(directory))
            source = SimpleNamespace(inventory=AsyncMock(side_effect=OSError('secret-token-and-host')))
            api = SimpleNamespace(verify_identity=AsyncMock(side_effect=ValueError('secret-token-and-host')))
            result = await verify_connections(path, environment=environment, checkmk=source, api=api, storage=SimpleNamespace(verify=lambda: None))
            self.assertEqual(result['status'], 'failed')
            self.assertNotIn('secret-token-and-host', canonical_json(result))
            source.inventory.assert_awaited_once()
            api.verify_identity.assert_awaited_once()

    async def test_missing_configured_host_cannot_pass_authority_check(self):
        with TemporaryDirectory() as directory:
            path, _, environment = configured(Path(directory))
            source = SimpleNamespace(inventory=AsyncMock(return_value={'hosts': [{'name': 'different'}], 'services': []}))
            api = SimpleNamespace(verify_identity=AsyncMock())
            result = await verify_connections(path, environment=environment, checkmk=source, api=api, storage=SimpleNamespace(verify=lambda: None))
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(next(c['status'] for c in result['checks'] if c['check'] == 'checkmk_inventory'), 'failed')

    async def test_cancellation_is_not_transformed_to_failed_successful_return(self):
        with TemporaryDirectory() as directory:
            path, _, environment = configured(Path(directory))
            source = SimpleNamespace(inventory=AsyncMock(side_effect=asyncio.CancelledError()))
            api = SimpleNamespace(verify_identity=AsyncMock())
            with self.assertRaises(asyncio.CancelledError):
                await verify_connections(path, environment=environment, checkmk=source, api=api, storage=SimpleNamespace(verify=lambda: None))
            api.verify_identity.assert_not_awaited()
