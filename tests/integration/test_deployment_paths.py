"""The unified configuration preserves the existing /opt/nerdush layout."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import yaml

from nerdush.app.configuration import read_configuration
from tests.config_support import relocated_configuration


class DeploymentPathTests(TestCase):
    def test_image_and_compose_preserve_the_existing_bind_mounted_layout(self):
        root = Path(__file__).resolve().parents[2]
        dockerfile = (root / 'Dockerfile').read_text(encoding='utf-8')
        compose = (root / 'deploy/docker-compose.yml.j2').read_text(encoding='utf-8')
        supervisor = (root / 'container-files/etc/supervisor.d/bot.conf').read_text(
            encoding='utf-8')
        self.assertNotIn('COPY src', dockerfile)
        self.assertNotIn('COPY sources', dockerfile)
        self.assertIn('context: "{{ nerdush_build_context }}"', compose)
        self.assertIn('{{ nerdush_dir }}:{{ nerdush_dir }}', compose)
        self.assertIn('PYTHONPATH: "{{ nerdush_code_dir }}/sources"', compose)
        self.assertNotIn('network_mode: host', compose)
        self.assertIn('redis://redis-stack:6379',
            (root / 'sources/config.yml').read_text(encoding='utf-8'))
        self.assertIn('/opt/nerdush/bot/code/sources/config.yml', supervisor)

    def test_unified_configuration_is_accepted_without_creating_directories(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = relocated_configuration(root)
            self.assertEqual(read_configuration(path).values, value)
            self.assertFalse((root / 'state').exists())
            self.assertFalse((root / 'nlp').exists())

    def test_compiled_directory_can_be_a_sibling_of_existing_models(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = relocated_configuration(root)
            value['runtime']['compiled_directory'] = str(root / 'nlp/compiled-v2')
            path.write_text(yaml.safe_dump(value, sort_keys=False), encoding='utf-8')
            self.assertEqual(read_configuration(path).values, value)

    def test_relative_or_overlapping_runtime_locations_are_rejected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = relocated_configuration(root)
            for location in ('nlp/compiled', str(root), str(root / 'state'),
                    str(root / 'state/cache'), str(root / 'nlp'),
                    str(root / 'nlp/stanza'), str(root / 'infra-nlp.json/cache')):
                changed = yaml.safe_load(yaml.safe_dump(value))
                changed['runtime']['compiled_directory'] = location
                path.write_text(yaml.safe_dump(changed, sort_keys=False), encoding='utf-8')
                with self.subTest(location=location), self.assertRaises(ValueError):
                    read_configuration(path)

    def test_symlink_cannot_redirect_cache_into_model_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = relocated_configuration(root)
            (root / 'nlp/stanza').mkdir(parents=True)
            (root / 'alias').symlink_to(root / 'nlp/stanza', target_is_directory=True)
            value['runtime']['compiled_directory'] = str(root / 'alias')
            path.write_text(yaml.safe_dump(value, sort_keys=False), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'overlaps'):
                read_configuration(path)

    def test_unknown_or_duplicate_settings_fail_closed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path, value, _ = relocated_configuration(root)
            value['runtime']['compiled_directroy'] = '/typo'
            path.write_text(yaml.safe_dump(value, sort_keys=False), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'fields_mismatch'):
                read_configuration(path)
            path.write_text('schema_version: 2\nschema_version: 2\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                read_configuration(path)
