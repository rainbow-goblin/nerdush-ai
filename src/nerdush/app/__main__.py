"""Explicit operator entry point. `check` never polls or sends a message."""

import argparse
import asyncio
from contextlib import nullcontext
import os
from pathlib import Path
import signal

from nerdush.contracts.base import canonical_json, strict_json
from nerdush.capabilities.infrastructure.catalog import Infrastructure
from nerdush.capabilities.infrastructure.protocols import CheckmkReader, SSHReader, NetworkReader
from nerdush.capabilities.infrastructure.livestatus import LivestatusClient
from .providers import load_providers
from .runtime import prepare_application
from .configuration import read_configuration
from .ownership import application_ownership
from nerdush.storage.redis import RedisBackend, RedisError


async def load_application(path, *, environment, configuration=None):
    inspected = configuration if configuration is not None else read_configuration(path)
    config, policy, assets = inspected.values, inspected.telegram, inspected.assets
    storage = RedisBackend.from_config(config['redis'], environment)
    await asyncio.to_thread(storage.verify)
    domain = Infrastructure(assets, checkmk=CheckmkReader(LivestatusClient(config['livestatus_socket'])),
        ssh=SSHReader(environment=environment), network=NetworkReader(), tenant_id=policy.tenant_id)
    community = environment.get('NERDUSH_SNMP_COMMUNITY', '')
    if community:
        from nerdush.capabilities.infrastructure.snmp import SnmpInterfaceService, TopologySettings
        domain.snmp = SnmpInterfaceService(TopologySettings(snmp_community=community))
    providers, profiles, classifier = load_providers(Path(config['config_root']) / 'providers.json', environment=environment)
    from .embeddings import load_embeddings
    embeddings = load_embeddings(Path(config['config_root']), environment=environment)
    token = environment.get(config['telegram_token_env'], '')
    from nerdush.knowledge.web import WebSearchPolicy, TavilySearch
    from nerdush.models.providers import JsonHTTP
    web_policy = WebSearchPolicy(**strict_json((Path(config['config_root'])/'web-search.json').read_text(encoding='utf-8')))
    web = TavilySearch(backend=storage.child('web'),policy=web_policy,http=JsonHTTP(),
        api_key=environment.get(web_policy.api_key_env,'')) if web_policy.enabled else None
    app = await prepare_application(storage=storage, directory=Path(config['directory']), config_root=Path(config['config_root']),
        model_dir=Path(config['model_dir']), domain=domain, providers=providers, profiles=profiles,
        classifier_candidates=classifier, telegram_policy=policy, token=token,web_search=web, embeddings=embeddings,
        compiled_directory=Path(config['compiled_directory']) if 'compiled_directory' in config else None)
    from nerdush.capabilities.infrastructure.discovery import DiscoveryPolicy, Network, InventoryRefresh, AnsibleFacts
    discovery = strict_json((Path(config['config_root'])/'discovery.json').read_text(encoding='utf-8'))
    settings = DiscoveryPolicy(**{**discovery,'networks':tuple(Network(**n) for n in discovery.get('networks',()))})
    domain.queries.retired_dns_zones = tuple(zone.casefold().strip('.') for zone in settings.retired_dns_zones)
    domain.discovery = InventoryRefresh(domain,domain.queries.store,settings,facts=AnsibleFacts(environment=environment))
    return app


async def serve(app, stop):
    """Independent polling, request processing and archive completion, one owner."""
    async def polling():
        from nerdush.transport.telegram.wire import SendRejected, SendUnknown
        while not stop.is_set():
            delay = 0
            try:
                await app.telegram.runner.poll_once()
            except SendUnknown:
                delay = 1
            except SendRejected as error:
                if error.code != 429:
                    raise
                delay = error.retry_after or 1
            if delay:
                try:
                    await asyncio.wait_for(stop.wait(), delay)
                except TimeoutError:
                    pass
    async def working():
        while not stop.is_set():
            await app.telegram.runner.work_once()
            for scope, _ in app.telegram.transport.store.sessions():
                await app.memory.run_archive_job(scope)
            try:
                await asyncio.wait_for(stop.wait(), .1)
            except TimeoutError:
                pass
    tasks = [asyncio.create_task(polling()), asyncio.create_task(working()), asyncio.create_task(stop.wait())]
    if app.domain.discovery is not None and app.domain.discovery.policy.enabled:
        tasks.append(asyncio.create_task(app.domain.discovery.run(stop)))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def main_async(args):
    if args.command in ('preflight', 'verify-connections'):
        from .readiness import preflight, verify_connections
        if args.command == 'preflight':
            report = preflight(args.config, environment=os.environ)
        else:
            report = await verify_connections(args.config, environment=os.environ)
        print(canonical_json(report))
        if report['status'] != 'passed':
            raise SystemExit(1)
        return
    # Lock BEFORE constructing stores or the compiled NLP cache, including `check`.
    inspected = read_configuration(args.config)
    cache_ownership = (application_ownership(Path(inspected.values['compiled_directory']))
        if 'compiled_directory' in inspected.values else nullcontext())
    with application_ownership(Path(inspected.values['directory'])), cache_ownership:
        app = await load_application(args.config, environment=os.environ, configuration=inspected)
        if args.command == 'check':
            print(canonical_json({'status':'configured','catalog_digest':app.catalog.fingerprint,
                'live_sources_verified':False, 'mutations_enabled':False}))
            return
        report = await app.recover()
        if args.command == 'scan':
            result = await app.domain.discovery.network.scan(app.domain.tenant_id,network_id=args.network_id,
                stage=args.stage,force=args.force_refresh)
            print(canonical_json(result))
            return
        if args.command == 'refresh':
            result = await app.domain.discovery.refresh(app.domain.tenant_id,force=args.force_refresh)
            print(canonical_json({'status':result['status'],'generation':result['graph']['generation'],'errors':result['errors']}))
            return
        if args.command == 'recover':
            print(canonical_json(report))
            return
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        try:
            await serve(app, stop)
        finally:
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(sig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('preflight','verify-connections','check','recover','run','refresh','scan'))
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--force-refresh', action='store_true')
    parser.add_argument('--network-id', default='')
    parser.add_argument('--stage',choices=('fping','fast','deep'),default='fping')
    args = parser.parse_args()
    try:
        asyncio.run(main_async(args))
    except (ValueError, OSError, RuntimeError, TypeError, KeyError, RedisError):
        # Configuration/IO errors must not dump credentials or provider payloads.
        raise SystemExit('V2 configuration or state is not ready; inspect the configured paths and policies.') from None


if __name__ == '__main__':
    main()
