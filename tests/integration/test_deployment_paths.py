"""Keep the existing model/cache locations without exposing other files to writes."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from nerdush.app.configuration import read_configuration


def configuration(root):
    policy = {'revision': 'path-test', 'tenant_id': 'test', 'bot_id': 99,
        'bot_username': 'path_test_bot', 'allowed_user_ids': [7]}
    (root / 'telegram.json').write_text(json.dumps(policy))
    (root / 'inventory.json').write_text(json.dumps({'tenant_id': 'test',
        'assets': [{'name': 'host'}]}))
    value = {'schema_id': 'nerdush.application/v1', 'redis': {'url_env': 'NERDUSH_REDIS_URL', 'namespace': 'nerdush:test:fixture', 'socket_timeout_seconds': 5, 'connect_timeout_seconds': 2, 'transaction_attempts': 16}, 'directory': str(root / 'state'),
        'config_root': str(root / 'policy'), 'model_dir': str(root / 'nlp/stanza'),
        'inventory_file': str(root / 'inventory.json'),
        'telegram_file': str(root / 'telegram.json'),
        'telegram_token_env': 'TEST_TOKEN', 'livestatus_socket': str(root / 'run/live')}
    return root / 'application.json', value


class DeploymentPathTests(TestCase):
    def test_existing_configuration_remains_accepted(self):
        with TemporaryDirectory() as directory:
            path, value = configuration(Path(directory))
            path.write_text(json.dumps(value))
            self.assertEqual(read_configuration(path).values, value)

    def test_compiled_directory_can_be_a_sibling_of_existing_models(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value = configuration(root)
            value['compiled_directory'] = str(root / 'nlp/compiled')
            path.write_text(json.dumps(value))
            self.assertEqual(read_configuration(path).values, value)
            self.assertFalse((root / 'state').exists())
            self.assertFalse((root / 'nlp').exists())

    def test_relative_or_overlapping_cache_location_is_rejected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value = configuration(root)
            for location in ('nlp/compiled', str(root), value['directory'],
                    str(root / 'state/cache'), str(root / 'nlp'),
                    value['model_dir'], str(root / 'policy/cache')):
                path.write_text(json.dumps({**value, 'compiled_directory': location}))
                with self.subTest(location=location), self.assertRaises(ValueError):
                    read_configuration(path)

    def test_symlink_cannot_redirect_cache_into_input_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value = configuration(root)
            (root / 'alias').symlink_to(root / 'nlp/stanza', target_is_directory=True)
            path.write_text(json.dumps({**value, 'compiled_directory': str(root / 'alias')}))
            with self.assertRaisesRegex(ValueError, 'overlaps'):
                read_configuration(path)

    def test_unknown_settings_are_not_silently_accepted(self):
        with TemporaryDirectory() as directory:
            path, value = configuration(Path(directory))
            path.write_text(json.dumps({**value, 'compiled_directroy': '/typo'}))
            with self.assertRaisesRegex(ValueError, 'unsupported_application'):
                read_configuration(path)
