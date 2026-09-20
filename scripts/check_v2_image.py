"""Offline container acceptance using real Stanza and temporary synthetic config.

Run inside Dockerfile.v2 with a provisioned five-language model mount. All outbound
connections are forbidden; no user inventory, credentials, Telegram or Redis is used.
"""

import argparse
import asyncio
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import socket
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from nerdush.app.__main__ import main_async
from nerdush.app.readiness import BINARIES, preflight
from nerdush.contracts.base import canonical_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-dir', type=Path, required=True)
    args = parser.parse_args()
    for binary in BINARIES:
        if not shutil.which(binary):
            raise RuntimeError('required_container_binary_missing:' + binary)
    import nerdush
    if Path(nerdush.__file__).resolve().parent != Path('/opt/nerdush/bot/code/src/nerdush'):
        raise RuntimeError('container_source_root_mismatch')
    if Path('/opt/nerdush/bot/code/sources').exists():
        raise RuntimeError('v1_must_not_be_in_v2_image')
    with TemporaryDirectory(prefix='nerdush-v2-image-') as directory:
        root = Path(directory)
        config = root / 'config'
        shutil.copytree('/opt/nerdush/bot/code/config/v2', config)
        policy = json.loads((config / 'telegram.json').read_text())
        policy.update(tenant_id='image-smoke', bot_id=99, bot_username='image_smoke_bot', allowed_user_ids=[7])
        (root / 'telegram.json').write_text(canonical_json(policy))
        (root / 'inventory.json').write_text(canonical_json({'tenant_id': 'image-smoke',
            'assets': [{'name': 'image-smoke-host'}]}))
        application = {'schema_id': 'nerdush.application/v1', 'directory': str(root / 'state'),
            'compiled_directory': str(root / 'nlp' / 'compiled'),
            'config_root': str(config), 'model_dir': str(args.model_dir),
            'inventory_file': str(root / 'inventory.json'), 'telegram_file': str(root / 'telegram.json'),
            'telegram_token_env': 'IMAGE_SMOKE_TOKEN', 'livestatus_socket': str(root / 'live')}
        path = root / 'application.json'
        path.write_text(canonical_json(application))
        provider_policy = json.loads((config / 'providers.json').read_text())
        environment = {c['api_key_env']: 'offline-placeholder' for c in provider_policy['connections'].values() if c['api_key_env']}
        environment['IMAGE_SMOKE_TOKEN'] = '99:offline_placeholder'
        # A listening source is deliberately absent. Even attempted IO is a failure.
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(root / 'live'))
            with patch.dict(os.environ, environment), \
                    patch.object(socket.socket, 'connect', side_effect=AssertionError('unexpected_network_io')), \
                    patch.object(socket.socket, 'connect_ex', side_effect=AssertionError('unexpected_network_io')):
                report = preflight(path, environment=environment)
                if report['status'] != 'passed' or (root / 'state').exists():
                    raise RuntimeError('container_preflight_failed:' + canonical_json(report))
                outputs = []
                for _ in range(2):
                    output = io.StringIO()
                    with redirect_stdout(output):
                        asyncio.run(main_async(SimpleNamespace(command='check', config=path)))
                    outputs.append(json.loads(output.getvalue()))
                if outputs[0] != outputs[1] or outputs[0]['live_sources_verified'] is not False:
                    raise RuntimeError('container_restart_readiness_mismatch')
                if not (root / 'nlp' / 'compiled' / 'understanding.json').is_file():
                    raise RuntimeError('compiled_nlp_cache_missing')
                if (root / 'state' / 'understanding.json').exists():
                    raise RuntimeError('compiled_nlp_cache_in_wrong_directory')
    print(canonical_json({'status': 'passed', 'stanza_languages': 5,
        'startup_checks': 2, 'outbound_connections': 0, 'deployment_accepted': False}))


if __name__ == '__main__':
    main()
