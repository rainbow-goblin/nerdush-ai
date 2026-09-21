"""Readiness checks for the unified configuration; no writes or inference."""

import asyncio
from datetime import datetime, timezone
from importlib.metadata import version as distribution_version
import os
from pathlib import Path
import shutil
import stat

from nerdush.capabilities.infrastructure.livestatus import LivestatusClient
from nerdush.capabilities.infrastructure.protocols import CheckmkReader
from nerdush.contracts.base import digest
from nerdush.transport.telegram.wire import BotAPI
from .configuration import read_configuration, read_inventory, telegram_policy
from .providers import load_providers
from .embeddings import load_embeddings


BINARIES = ('ssh', 'ansible', 'fping', 'nmap', 'ping', 'traceroute')
DISTRIBUTIONS = ('pydantic', 'langgraph', 'stanza', 'torch', 'pysnmp', 'yappi',
                 'langdetect', 'ansible-core', 'redis', 'hiredis', 'PyYAML')


def preflight(path: Path, *, environment, which=shutil.which,
              version=distribution_version):
    """Inspect local inputs and dependencies without opening Redis or sockets."""
    checks = []

    def record(name, test):
        try:
            passed = bool(test())
        except Exception:
            passed = False
        checks.append({'check': name, 'status': 'passed' if passed else 'failed'})
        return passed

    try:
        inspected = read_configuration(path)
    except Exception:
        return _report([{'check': 'configuration', 'status': 'failed'}])
    checks.append({'check': 'configuration', 'status': 'passed'})
    config = inspected.values
    runtime, topology = config['runtime'], config['topology']

    def model_configuration():
        load_providers(config['llm'], environment=environment)
        load_embeddings(config['llm'], environment=environment)
        files = _nlp_source_files(runtime)
        return bool(files) and all(_readable_file(item) for item in files)

    from nerdush.storage.redis import RedisBackends
    record('redis_configuration', lambda: RedisBackends.from_config(config['redis']))
    record('policies_and_model_credentials', model_configuration)
    token = environment.get(inspected.telegram['token_env'], '')
    record('telegram_token_identity', lambda: BotAPI(token=token,
        policy=telegram_policy(inspected.telegram, token, 'pending_bot')))
    assets = ()
    def inventory():
        nonlocal assets
        assets = read_inventory(Path(topology['runtime_inventory_path']), topology,
                                environment=environment)
        return assets
    for key in ('ansible_config_path', 'ansible_vault_vars_path',
                'ansible_vault_password_file'):
        record(key, lambda key=key: _readable_file(Path(topology[key])))
    record('inventory_nonempty', inventory)
    record('livestatus_socket', lambda: stat.S_ISSOCK(
        Path(config['checkmk']['livestatus_socket']).stat().st_mode))

    for key, destination in (
            ('state_directory', Path(runtime['state_directory'])),
            ('nlp_compiled_catalog_file', Path(runtime['nlp_compiled_catalog_file']).parent)):
        ancestor = destination
        while not ancestor.exists() and ancestor.parent != ancestor:
            ancestor = ancestor.parent
        record(key + '_access', lambda ancestor=ancestor:
            ancestor.is_dir() and os.access(ancestor, os.W_OK | os.X_OK))
    for binary in BINARIES:
        record('binary:' + binary, lambda binary=binary: bool(which(binary)))
    for distribution in DISTRIBUTIONS:
        record('dependency:' + distribution,
               lambda distribution=distribution: bool(version(distribution)))
    record('ansible_askpass_supported', lambda:
        tuple(int(n) for n in version('ansible-core').split('.')[:2]) >= (2, 19))

    def models():
        model_dir = Path(runtime['model_directory'])
        return (version('stanza') == inspected.linguistics.stanza_version
                and _readable_file(model_dir / 'resources.json')
                and all((model_dir / item.language).is_dir()
                        for item in inspected.linguistics.languages))
    record('stanza_provisioned', models)
    for asset in assets:
        if asset.platform == 'checkmk':
            continue
        def ssh_files(asset=asset):
            if not asset.address or not asset.ssh_user:
                return False
            paths = [Path(asset.known_hosts)] if asset.known_hosts else []
            if asset.private_key:
                paths.append(Path(asset.private_key))
            return all(item.is_absolute() and _readable_file(item) for item in paths)
        record('ssh_identity:' + asset.name, ssh_files)

    nlp_content = [(str(item), digest(item.read_bytes().hex()))
                   for item in _nlp_source_files(runtime)]
    fingerprint = digest([config, digest(Path(path).read_bytes().hex()),
        digest(Path(topology['runtime_inventory_path']).read_bytes().hex()),
        nlp_content])
    return _report(checks, configuration_digest=fingerprint)


def _readable_file(path):
    return path.is_file() and os.access(path, os.R_OK) and path.stat().st_size > 0


def _nlp_source_files(runtime):
    result = [Path(runtime['nlp_tool_catalog_file'])]
    for key in ('nlp_actions_directory', 'nlp_datasets_directory',
                'nlp_evidence_directory'):
        directory = Path(runtime[key])
        if not directory.is_dir() or not os.access(directory, os.R_OK | os.X_OK):
            return ()
        result.extend(sorted(directory.rglob('*.yml')))
    return tuple(result)


def _report(checks, **extra):
    return {'schema_id': 'nerdush.preflight-report/v1',
        'status': 'passed' if all(c['status'] == 'passed' for c in checks) else 'failed',
        'checked_at': datetime.now(timezone.utc).isoformat(), 'checks': checks,
        'live_sources_verified': False, 'deployment_accepted': False, **extra}


async def verify_connections(path: Path, *, environment, checkmk=None, api=None,
                             storage=None):
    """Make one read-only attempt per endpoint; never poll or write."""
    inspected = read_configuration(path)
    config = inspected.values
    checkmk_config = config['checkmk']
    source = checkmk or CheckmkReader(LivestatusClient(
        checkmk_config['livestatus_socket'],
        timeout_seconds=checkmk_config['query_timeout_seconds'],
        max_concurrent_queries=checkmk_config['max_concurrent_queries']))
    token = environment.get(inspected.telegram['token_env'], '')
    if api is None:
        api = BotAPI(token=token,
            policy=telegram_policy(inspected.telegram, token, 'pending_bot'))
    checks = []

    async def check(name, operation):
        try:
            result = await operation()
            checks.append({'check': name, 'status': 'passed', **result})
        except asyncio.CancelledError:
            raise
        except Exception:
            checks.append({'check': name, 'status': 'failed'})

    async def monitoring():
        raw = await source.inventory()
        configured = read_inventory(Path(config['topology']['runtime_inventory_path']),
                                    config['topology'], environment=environment)
        monitored_names = {row['name'] for row in raw['hosts']}
        # Non-Checkmk targets may legitimately exist only in Ansible inventory.
        missing = {asset.name for asset in configured if asset.platform == 'checkmk'} - monitored_names
        if missing:
            raise ValueError('configured_hosts_missing_from_authority')
        return {'hosts': len(raw['hosts']), 'services': len(raw['services'])}

    async def telegram():
        await api.verify_identity()
        return {}

    async def redis():
        if storage is None:
            from nerdush.storage.redis import RedisBackends
            backend = RedisBackends.from_config(config['redis'])
        else:
            backend = storage
        await asyncio.to_thread(backend.verify)
        return {}

    await check('redis_stack', redis)
    await check('checkmk_inventory', monitoring)
    await check('telegram_identity_and_polling_mode', telegram)
    return {'schema_id': 'nerdush.connection-report/v1',
        'checked_at': datetime.now(timezone.utc).isoformat(),
        'status': 'passed' if all(c['status'] == 'passed' for c in checks) else 'failed',
        'checks': checks, 'model_inference_verified': False,
        'ssh_snmp_verified': False, 'telegram_delivery_verified': False,
        'deployment_accepted': False}
