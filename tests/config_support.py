"""Relocate the checked-in unified configuration into an isolated test root."""

from pathlib import Path
import shutil

import yaml


ROOT = Path(__file__).resolve().parents[1]


def relocated_configuration(root: Path, *, create_inputs=False):
    value = yaml.safe_load((ROOT / 'sources/config.yml').read_text(encoding='utf-8'))
    value['runtime'].update(
        state_directory=str(root / 'state'),
        model_directory=str(root / 'nlp/stanza'),
        nlp_actions_directory=str(root / 'nlp/source/actions'),
        nlp_datasets_directory=str(root / 'nlp/source/datasets'),
        nlp_evidence_directory=str(root / 'nlp/source/evidence'),
        nlp_tool_catalog_file=str(root / 'nlp/source/tool-catalog.v1.yml'),
        nlp_compiled_catalog_file=str(root / 'nlp/compiled/understanding.json'),
    )
    value['checkmk']['livestatus_socket'] = str(root / 'run/live')
    value['topology'].update(
        runtime_inventory_path=str(root / 'ansible-hosts'),
        ansible_config_path=str(root / 'ansible.cfg'),
        ansible_vault_vars_path=str(root / 'vault-vars.yml'),
        ansible_vault_password_file=str(root / 'vault-pass.txt'),
        pfsense_known_hosts_path=str(root / 'known_hosts'),
        juniper_netconf_private_key_file=str(root / 'id_rsa'),
        snmp_community='fixture-community',
    )
    value['profiling']['output_dir'] = str(root / 'profiles')
    value['redis'].update(url='redis://127.0.0.1:6379',
                          namespace='nerdush:test:configuration')
    path = root / 'config.yml'
    path.write_text(yaml.safe_dump(value, sort_keys=False, allow_unicode=True),
                    encoding='utf-8')
    if create_inputs:
        (root / 'run').mkdir(parents=True)
        models = root / 'nlp/stanza'
        models.mkdir(parents=True)
        (models / 'resources.json').write_text('{}', encoding='utf-8')
        for language in ('en', 'es', 'he', 'pt', 'ru'):
            (models / language).mkdir()
        shutil.copytree(ROOT / 'resources/nlp', root / 'nlp/source')
        (root / 'known_hosts').write_text('192.0.2.1 fixture-host-key\n', encoding='utf-8')
        (root / 'id_rsa').write_text('fixture-private-key\n', encoding='utf-8')
        (root / 'ansible.cfg').write_text('[defaults]\n', encoding='utf-8')
        (root / 'vault-vars.yml').write_text('{}\n', encoding='utf-8')
        (root / 'vault-pass.txt').write_text('fixture-vault-password\n', encoding='utf-8')
        (root / 'ansible-hosts').write_text(
            '[production]\nfixture-host ansible_host=192.0.2.1 ansible_user=reader\n',
            encoding='utf-8')
    environment = {name: 'fixture-secret' for name in
        ('OPENAI_API_KEY', 'FIREWORKS_API_KEY', 'GEMINI_API_KEY', 'TAVILY_API_KEY')}
    environment[value['telegram']['token_env']] = '99:fixture_secret'
    return path, value, environment
