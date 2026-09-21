"""Explicit operator entry point. `check` never polls or sends a message."""

import argparse
import asyncio
import logging
import os
from pathlib import Path
import signal

from nerdush.contracts.base import canonical_json
from nerdush.capabilities.infrastructure.catalog import Infrastructure
from nerdush.capabilities.infrastructure.protocols import CheckmkReader, SSHReader, NetworkReader
from nerdush.capabilities.infrastructure.livestatus import LivestatusClient
from .providers import load_providers
from .runtime import prepare_application
from .configuration import (merge_monitored_assets, read_configuration,
                            read_inventory, telegram_policy)
from .ownership import application_ownership
from nerdush.storage.redis import RedisBackends, RedisError


async def load_application(path, *, environment, configuration=None, api=None,
                           checkmk=None):
    inspected = configuration if configuration is not None else read_configuration(path)
    config = inspected.values
    storage = RedisBackends.from_config(config['redis'])
    await asyncio.to_thread(storage.verify)
    checkmk_config = config['checkmk']
    source = checkmk or CheckmkReader(LivestatusClient(
        checkmk_config['livestatus_socket'],
        timeout_seconds=checkmk_config['query_timeout_seconds'],
        max_concurrent_queries=checkmk_config['max_concurrent_queries']))
    topology = config['topology']
    inventory = read_inventory(Path(topology['runtime_inventory_path']), topology,
                               environment=environment)
    monitored = await source.inventory()
    assets = merge_monitored_assets(inventory, monitored['hosts'])

    token = environment.get(inspected.telegram['token_env'], '')
    policy = telegram_policy(inspected.telegram, token, 'pending_bot')
    if api is None:
        from nerdush.transport.telegram.wire import BotAPI
        api = BotAPI(token=token, policy=policy)
        await api.verify_identity()
        policy = api.policy
    else:
        # Injected test adapters do not own identity; the caller supplies a
        # policy-compatible API and the token still binds the configured bot id.
        username = getattr(getattr(api, 'policy', None), 'bot_username', 'fixture_bot')
        policy = telegram_policy(inspected.telegram, token, username)

    domain = Infrastructure(assets, checkmk=source,
        ssh=SSHReader(binary=topology['linux_ssh_binary'], environment=environment,
            connect_timeout_seconds=topology['linux_ssh_connect_timeout_seconds'],
            linux_timeout_seconds=topology['linux_proc_tool_timeout_seconds'],
            junos_timeout_seconds=topology['juniper_netconf_timeout_seconds'],
            pfsense_timeout_seconds=topology['pfsense_config_timeout_seconds'],
            linux_max_output_bytes=topology['linux_ssh_max_output_bytes'],
            pfsense_max_bytes=topology['pfsense_config_max_bytes']),
        network=NetworkReader(
            allowed_ports=topology['network_probe_allowed_ports'],
            timeout_seconds=topology['network_probe_timeout_seconds'],
            max_count=topology['network_probe_max_count'],
            max_hops=topology['network_probe_max_hops']), tenant_id=policy.tenant_id)
    from nerdush.capabilities.infrastructure.snmp import SnmpInterfaceService, TopologySettings
    domain.snmp = SnmpInterfaceService(TopologySettings(
        snmp_community=topology['snmp_community'], snmp_version=topology['snmp_version'],
        snmp_port=topology['snmp_port'],
        snmp_tool_timeout_seconds=topology['snmp_tool_timeout_seconds'],
        snmp_tool_retries=topology['snmp_tool_retries'],
        snmp_tool_global_concurrency=topology['snmp_tool_global_concurrency'],
        snmp_tool_batch_size=topology['snmp_tool_batch_size']))
    providers, profiles, classifier = load_providers(config['llm'], environment=environment)
    from .embeddings import load_embeddings
    embeddings = load_embeddings(config['llm'], environment=environment)
    from nerdush.knowledge.web import TavilySearch
    from nerdush.models.providers import JsonHTTP
    web_policy = inspected.web_search
    web = TavilySearch(backend=storage.runtime.child('web'),policy=web_policy,http=JsonHTTP(),
        api_key=environment.get(web_policy.api_key_env,'')) if web_policy.enabled else None
    runtime = config['runtime']
    app = await prepare_application(storage=storage,
        directory=Path(runtime['state_directory']),
        model_dir=Path(runtime['model_directory']),
        nlp_actions_directory=Path(runtime['nlp_actions_directory']),
        nlp_datasets_directory=Path(runtime['nlp_datasets_directory']),
        nlp_evidence_directory=Path(runtime['nlp_evidence_directory']),
        nlp_tool_catalog_file=Path(runtime['nlp_tool_catalog_file']),
        nlp_compiled_catalog_file=Path(runtime['nlp_compiled_catalog_file']),
        domain=domain, providers=providers, profiles=profiles,
        classifier_candidates=classifier.candidates,
        classifier_comparison_candidates=classifier.comparison_candidates,
        classifier_comparison_max_pending=classifier.comparison_max_pending,
        classifier_context_policy=classifier.context,
        classifier_semantic_cache_enabled=classifier.semantic_cache_enabled,
        classifier_semantic_cache_policy=classifier.semantic_cache,
        telegram_policy=policy, api=api,
        web_search=web, embeddings=embeddings,
        acquisition_policy=inspected.acquisition,
        composition_policy=inspected.composition,
        engine_policy=inspected.engines,
        knowledge_policy=inspected.knowledge,
        lifecycle_policy=inspected.lifecycle,
        memory_policy=inspected.memory,
        planning_policy=inspected.planning,
        linguistic_settings=inspected.linguistics,
        profiling=config['profiling'])
    from nerdush.capabilities.infrastructure.discovery import InventoryRefresh, AnsibleFacts
    settings = inspected.discovery
    domain.queries.retired_dns_zones = tuple(zone.casefold().strip('.') for zone in settings.retired_dns_zones)
    domain.discovery = InventoryRefresh(domain, domain.queries.store, settings,
        facts=AnsibleFacts(environment=environment,
            binary=topology['ansible_inventory_binary'].removesuffix('-inventory'),
            timeout_seconds=topology['ansible_facts_timeout_seconds'],
            forks=topology['ansible_forks'],
            gather_subset=topology['ansible_gather_subset']))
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
            completed = await app.telegram.runner.work_once()
            for scope, _ in app.telegram.transport.store.sessions():
                completed += await app.memory.run_archive_job(scope) is not None
            if not completed:
                await app.telegram.runner.wait_for_work(
                    stop, timeout=app.memory.policy.job_lease_seconds)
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
    inspected = read_configuration(args.config)
    from nerdush.observability.logging import configure_logging
    configure_logging(inspected.values['logging'])
    # Lock BEFORE constructing stores or the compiled NLP cache, including `check`.
    runtime = inspected.values['runtime']
    cache_ownership = application_ownership(
        Path(runtime['nlp_compiled_catalog_file']).parent)
    with application_ownership(Path(runtime['state_directory'])), cache_ownership:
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
        await app.telegram.transport.api.ensure_commands()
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
    except (ValueError, OSError, RuntimeError, TypeError, KeyError, RedisError) as error:
        # Configuration/IO errors must not dump credentials or provider payloads.
        from nerdush.observability.logging import diagnostics
        logging.getLogger(__name__).error("APPLICATION_START_FAILED error_type=%s",
            type(error).__name__, exc_info=diagnostics().exception_tracebacks)
        raise SystemExit('V2 configuration or state is not ready; inspect the configured paths and policies.') from None


if __name__ == '__main__':
    main()
