import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import yaml

from nerdush.app.__main__ import main_async
from nerdush.app.configuration import read_configuration
from nerdush.app.ownership import application_ownership
from nerdush.app.readiness import preflight, verify_connections
from nerdush.capabilities.infrastructure.protocols import CheckmkReader
from nerdush.contracts.base import canonical_json
from nerdush.transport.telegram.wire import BotAPI
from tests.config_support import relocated_configuration
from tests.transport.fixtures import policy


def inspect(path, environment, **kwargs):
    return preflight(path, environment=environment, which=lambda _: '/fixture/bin',
        version=lambda name: '1.14.0' if name == 'stanza' else
            '2.19.13' if name == 'ansible-core' else '1.0', **kwargs)


class ConfigurationTests(TestCase):
    def test_state_overlap_and_symlink_alias_are_rejected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = relocated_configuration(root)
            for location in (root, Path(value['runtime']['model_directory']) / 'state'):
                changed = yaml.safe_load(yaml.safe_dump(value))
                changed['runtime']['state_directory'] = str(location)
                path.write_text(yaml.safe_dump(changed, sort_keys=False), encoding='utf-8')
                with self.subTest(location=location), self.assertRaisesRegex(ValueError, 'overlaps'):
                    read_configuration(path)
            (root / 'models').mkdir()
            (root / 'alias').symlink_to(root / 'models', target_is_directory=True)
            value['runtime']['model_directory'] = str(root / 'models')
            value['runtime']['state_directory'] = str(root / 'alias')
            path.write_text(yaml.safe_dump(value, sort_keys=False), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'overlaps'):
                read_configuration(path)

    def test_duplicate_key_and_empty_allowlist_fail_closed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = relocated_configuration(root)
            path.write_text('schema_version: 2\nschema_version: 2\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                read_configuration(path)
            value['telegram']['allowed_user_ids'] = []
            path.write_text(yaml.safe_dump(value, sort_keys=False), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'authorization'):
                read_configuration(path)

    def test_missing_credentials_are_sanitized_and_preflight_does_not_create_state(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = relocated_configuration(root, create_inputs=True)
            environment.pop('OPENAI_API_KEY')
            report = inspect(path, environment)
            checks = {c['check']: c['status'] for c in report['checks']}
            self.assertEqual(checks['policies_and_model_credentials'], 'failed')
            self.assertEqual(checks['livestatus_socket'], 'failed')
            self.assertNotIn('fixture-secret', canonical_json(report))
            self.assertFalse((root / 'state').exists())

    def test_ssh_identity_files_are_checked(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = relocated_configuration(root, create_inputs=True)
            (root / 'ansible-hosts').write_text(
                '[production]\nfixture-host ansible_host=192.0.2.1 '
                f'ansible_user=reader ansible_private_key_file={root / "id_rsa"}\n',
                encoding='utf-8')
            (root / 'id_rsa').unlink()
            report = inspect(path, environment)
            self.assertIn({'check': 'ssh_identity:fixture-host', 'status': 'failed'}, report['checks'])
            (root / 'id_rsa').write_text('fixture-private-key\n', encoding='utf-8')
            report = inspect(path, environment)
            self.assertIn({'check': 'ssh_identity:fixture-host', 'status': 'passed'}, report['checks'])

    def test_successful_preflight_never_opens_store_or_connects(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = relocated_configuration(root, create_inputs=True)
            try:
                listener = socket.socket(socket.AF_UNIX)
            except PermissionError:
                self.skipTest('local environment denies AF_UNIX sockets')
            with listener:
                listener.bind(str(root / 'run/live'))
                with patch('redis.Redis.execute_command', side_effect=AssertionError('storage forbidden')), \
                        patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')):
                    report = inspect(path, environment)
            self.assertEqual(report['status'], 'passed', report)
            self.assertFalse((root / 'state').exists())
            self.assertFalse(report['live_sources_verified'])

    def test_missing_model_does_not_claim_readiness(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = relocated_configuration(root, create_inputs=True)
            (root / 'nlp/stanza/resources.json').unlink()
            report = inspect(path, environment)
            self.assertIn({'check': 'stanza_provisioned', 'status': 'failed'}, report['checks'])


class OwnershipTests(IsolatedAsyncioTestCase):
    async def test_shared_compiled_catalog_parent_is_locked_before_construction(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = relocated_configuration(root)
            compiled = Path(value['runtime']['nlp_compiled_catalog_file']).parent
            with application_ownership(compiled):
                with patch('nerdush.app.__main__.load_application', new=AsyncMock()) as loader:
                    with self.assertRaises(BlockingIOError):
                        await main_async(SimpleNamespace(command='check', config=path))
                    loader.assert_not_awaited()

    async def test_locked_state_uses_same_configuration_snapshot(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = relocated_configuration(root)
            seen = []
            async def construct(path, *, environment, configuration):
                changed = yaml.safe_load(yaml.safe_dump(value))
                changed['runtime']['state_directory'] = str(root / 'different-state')
                path.write_text(yaml.safe_dump(changed, sort_keys=False), encoding='utf-8')
                seen.append(configuration.values['runtime']['state_directory'])
                return SimpleNamespace(catalog=SimpleNamespace(fingerprint='fixture-catalog'))
            with patch('nerdush.app.__main__.load_application', new=construct), patch('builtins.print'):
                await main_async(SimpleNamespace(command='check', config=path))
            self.assertEqual(seen, [str(root / 'state')])
            self.assertFalse((root / 'different-state').exists())

    async def test_failed_preflight_exits_nonzero_without_loading_application(self):
        with TemporaryDirectory() as directory:
            with patch('nerdush.app.__main__.load_application', new=AsyncMock()) as loader, \
                    patch('builtins.print'):
                with self.assertRaises(SystemExit) as caught:
                    await main_async(SimpleNamespace(command='preflight', config=Path(directory) / 'absent'))
                self.assertEqual(caught.exception.code, 1)
                loader.assert_not_awaited()


class ConnectionTests(IsolatedAsyncioTestCase):
    async def test_reads_authority_and_bot_metadata_without_polling_or_writes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, _, environment = relocated_configuration(root, create_inputs=True)
            calls = []
            class Source:
                async def query(self, table, columns):
                    calls.append(table)
                    return [{'name': 'fixture-host'}] if table == 'hosts' else [{'host_name': 'fixture-host'}]
            wire = []
            def exchange(method, body, content_type):
                wire.append(method)
                result = {'id': 99, 'is_bot': True, 'username': policy().bot_username} if method == 'getMe' else {'url': ''}
                return 200, json.dumps({'ok': True, 'result': result}).encode()
            api = BotAPI(token=environment['NERDUSH_TELEGRAM_BOT_TOKEN'], policy=policy(), exchange=exchange)
            result = await verify_connections(path, environment=environment,
                checkmk=CheckmkReader(Source()), api=api,
                storage=SimpleNamespace(verify=lambda: None))
            self.assertEqual(result['status'], 'passed')
            self.assertEqual(calls, ['hosts', 'services'])
            self.assertEqual(wire, ['getMe', 'getWebhookInfo'])
            self.assertFalse(result['telegram_delivery_verified'])

    async def test_connection_errors_are_sanitized(self):
        with TemporaryDirectory() as directory:
            path, _, environment = relocated_configuration(Path(directory), create_inputs=True)
            source = SimpleNamespace(inventory=AsyncMock(side_effect=OSError('secret-token-and-host')))
            api = SimpleNamespace(verify_identity=AsyncMock(side_effect=ValueError('secret-token-and-host')))
            result = await verify_connections(path, environment=environment, checkmk=source,
                api=api, storage=SimpleNamespace(verify=lambda: None))
            self.assertEqual(result['status'], 'failed')
            self.assertNotIn('secret-token-and-host', canonical_json(result))
