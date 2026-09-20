"""Explicit readiness checks. No storage construction, polling, sends or inference."""

import asyncio
from datetime import datetime, timezone
from importlib.metadata import version as distribution_version
import os
from pathlib import Path
import shutil
import stat

from nerdush.capabilities.infrastructure.discovery import DiscoveryPolicy, Network
from nerdush.capabilities.infrastructure.livestatus import LivestatusClient
from nerdush.capabilities.infrastructure.protocols import CheckmkReader
from nerdush.contracts.base import digest, strict_json
from nerdush.knowledge.web import WebSearchPolicy
from nerdush.transport.telegram.wire import BotAPI
from .acquisition import acquisition_policy
from .composition import composition_policy
from .configuration import read_configuration
from .engines import engine_policy
from .knowledge import knowledge_policy
from .lifecycle import lifecycle_policy
from .memory import memory_policy
from .planning import planning_policy
from .providers import load_providers
from .understanding import linguistic_settings


BINARIES = ('ssh', 'ansible', 'fping', 'nmap', 'ping', 'traceroute')
DISTRIBUTIONS = ('pydantic', 'langgraph', 'stanza', 'torch', 'pysnmp', 'yappi', 'ansible-core', 'redis')


def preflight(path: Path, *, environment, which=shutil.which, version=distribution_version):
    """Inspect configured files and installed dependencies; never create the state dir.

    Exception text, secret values, inventory and remote response bodies are excluded
    from reports. A passing report is a prerequisite, not live acceptance.
    """
    checks = []

    def record(name, test):
        try:
            passed = test()
        except Exception:
            passed = False
        checks.append({'check': name, 'status': 'passed' if passed else 'failed'})
        return bool(passed)

    try:
        inspected = read_configuration(path)
    except Exception:
        return _report([{'check': 'configuration', 'status': 'failed'}])
    checks.append({'check': 'configuration', 'status': 'passed'})
    config, policy, assets = inspected.values, inspected.telegram, inspected.assets
    root = Path(config['config_root'])

    def policies():
        for name, reader in (('acquisition', acquisition_policy), ('composition', composition_policy),
                ('engines', engine_policy), ('knowledge', knowledge_policy), ('lifecycle', lifecycle_policy),
                ('memory', memory_policy), ('planning', planning_policy), ('linguistics', linguistic_settings)):
            reader(root / (name + '.json'))
        value = strict_json((root / 'discovery.json').read_text(encoding='utf-8'))
        discovery = DiscoveryPolicy(**{**value, 'networks': tuple(Network(**n) for n in value.get('networks', ()))})
        if discovery.enabled and not discovery.networks:
            return False
        if discovery.nvdct_path and not _readable_file(Path(discovery.nvdct_path)):
            return False
        web = WebSearchPolicy(**strict_json((root / 'web-search.json').read_text(encoding='utf-8')))
        if web.enabled and not environment.get(web.api_key_env):
            return False
        # Validate every provider, profile and classifier; construction performs no IO.
        load_providers(root / 'providers.json', environment=environment)
        from .embeddings import load_embeddings
        load_embeddings(root, environment=environment)
        strict_json((root / 'infra-nlp.json').read_text(encoding='utf-8'))
        return True

    from nerdush.storage.redis import RedisBackend
    record('redis_configuration', lambda: bool(RedisBackend.from_config(config['redis'], environment)))
    record('policies_and_model_credentials', policies)
    record('telegram_token_identity', lambda: bool(BotAPI(
        token=environment.get(config['telegram_token_env'], ''), policy=policy)))
    record('inventory_nonempty', lambda: bool(assets))
    record('livestatus_socket', lambda: stat.S_ISSOCK(Path(config['livestatus_socket']).stat().st_mode))
    state = Path(config['directory'])
    ancestor = state
    while not ancestor.exists() and ancestor.parent != ancestor:
        ancestor = ancestor.parent
    record('state_directory_access', lambda: ancestor.is_dir() and os.access(ancestor, os.W_OK | os.X_OK))
    if 'compiled_directory' in config:
        cache_ancestor = Path(config['compiled_directory'])
        while not cache_ancestor.exists() and cache_ancestor.parent != cache_ancestor:
            cache_ancestor = cache_ancestor.parent
        record('compiled_directory_access', lambda: cache_ancestor.is_dir()
            and os.access(cache_ancestor, os.W_OK | os.X_OK))
    for binary in BINARIES:
        record('binary:' + binary, lambda binary=binary: bool(which(binary)))
    for distribution in DISTRIBUTIONS:
        record('dependency:' + distribution, lambda distribution=distribution: bool(version(distribution)))
    record('ansible_askpass_supported', lambda: tuple(int(n) for n in version('ansible-core', 'redis').split('.')[:2]) >= (2, 19))

    def models():
        settings = linguistic_settings(root / 'linguistics.json')
        model_dir = Path(config['model_dir'])
        return (version('stanza') == settings.stanza_version
                and _readable_file(model_dir / 'resources.json')
                and all((model_dir / lang.language).is_dir() for lang in settings.languages))
    record('stanza_provisioned', models)
    for asset in assets:
        if asset.platform == 'checkmk':
            continue
        def ssh_files(asset=asset):
            if not asset.address or not asset.ssh_user or not asset.known_hosts:
                return False
            paths = [Path(asset.known_hosts)]
            if asset.private_key:
                paths.append(Path(asset.private_key))
            if not all(p.is_absolute() and _readable_file(p) for p in paths):
                return False
            if any(state.resolve() == p.resolve() or state.resolve() in p.resolve().parents for p in paths):
                return False
            if asset.password_env:
                password = environment.get(asset.password_env, '')
                if not password or '\x00' in password:
                    return False
            # SSH-agent-only authentication is accepted, but must be available.
            if asset.private_key or asset.password_env:
                return True
            agent = environment.get('SSH_AUTH_SOCK', '')
            return bool(agent and stat.S_ISSOCK(Path(agent).stat().st_mode))
        record('ssh_identity:' + asset.name, ssh_files)
    # Fingerprint operator inputs, not private keys or environment values.
    fingerprint = digest([config, policy.model_dump(mode='json'),
        digest(Path(config['inventory_file']).read_bytes().hex()),
        [(p.name, digest(p.read_bytes().hex())) for p in sorted(root.glob('*.json'))]])
    return _report(checks, configuration_digest=fingerprint)


def _readable_file(path):
    return path.is_file() and os.access(path, os.R_OK) and path.stat().st_size > 0


def _report(checks, **extra):
    return {'schema_id': 'nerdush.preflight-report/v1',
        'status': 'passed' if all(c['status'] == 'passed' for c in checks) else 'failed',
        'checked_at': datetime.now(timezone.utc).isoformat(), 'checks': checks,
        'live_sources_verified': False, 'deployment_accepted': False, **extra}


async def verify_connections(path: Path, *, environment, checkmk=None, api=None, storage=None):
    """One explicit attempt per read-only endpoint. No application stores or models."""
    inspected = read_configuration(path)
    config, policy = inspected.values, inspected.telegram
    source = checkmk or CheckmkReader(LivestatusClient(config['livestatus_socket']))
    api = api or BotAPI(token=environment.get(config['telegram_token_env'], ''), policy=policy)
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
        if not {a.name for a in inspected.assets}.issubset({row['name'] for row in raw['hosts']}):
            raise ValueError('configured_hosts_missing_from_authority')
        return {'hosts': len(raw['hosts']), 'services': len(raw['services'])}
    async def telegram():
        await api.verify_identity()
        return {}
    async def redis():
        from nerdush.storage.redis import RedisBackend
        backend = storage or RedisBackend.from_config(config['redis'], environment)
        await asyncio.to_thread(backend.verify)
        return {}
    await check('redis_stack', redis)
    await check('checkmk_inventory', monitoring)
    await check('telegram_identity_and_polling_mode', telegram)
    return {'schema_id': 'nerdush.connection-report/v1', 'checked_at': datetime.now(timezone.utc).isoformat(),
        'status': 'passed' if all(c['status'] == 'passed' for c in checks) else 'failed',
        'checks': checks, 'model_inference_verified': False, 'ssh_snmp_verified': False,
        'telegram_delivery_verified': False, 'deployment_accepted': False}
