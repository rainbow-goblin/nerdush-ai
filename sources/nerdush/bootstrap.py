# Construct the runtime dependency graph from validated settings.
# This module wires stores, collectors, model clients, the agent, and the Telegram
# adapter; it should not own request-specific evidence.

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from nerdush.agent import AgentService
from nerdush.agent.infrastructure_tool import register_infrastructure_tool
from nerdush.agent.dns_tool import register_dns_tool
from nerdush.agent.web_tool import register_web_tools
from nerdush.agent.segment_tools import build_conversation_segment_tools
from nerdush.config import Settings
from nerdush.organization import OrganizationService, organization_scope, scoped_job
from nerdush.network import NetworkDiscoveryService
from nerdush.dns_resolution import DnsResolutionService
from nerdush.infrastructure_query import InfrastructureQueryService
from nerdush.infrastructure_query.collectors import build_collectors
from nerdush.infrastructure_query.external_network import ExternalNetworkDiagnostics
from nerdush.discovery.network_probe_tools import NetworkProbeService
from nerdush.discovery.rdap import RdapService
from nerdush.lql import LivestatusQueryService
from nerdush.memory import (
    ConversationSegmentManager,
    ConversationSegmentStore,
    PersistenceOutbox,
    PersistenceWorker,
    RedisClients,
    SegmentSummarizer,
    SessionPassportStore,
    SessionRepository,
    TurnReceiptRepository,
    build_conversation_checkpointer,
)
from nerdush.models import EmbeddingRegistry, ModelRegistry
from nerdush.observability import ProfilerService, RequestTimingRegistry
from nerdush.routing import NlpRouter
from nerdush.ssh_keys import secure_private_keys
from nerdush.tool_runtime import collector_source_enabled
from nerdush.topology2.query import GraphQueryService
from nerdush.topology2.repository import Topology2Repository, build_repository
from nerdush.websearch import TavilySearchService


@dataclass(slots=True)
class Container:
    settings: Settings
    network_discovery: NetworkDiscoveryService
    dns_resolution: DnsResolutionService
    redis: RedisClients
    sessions: SessionRepository
    turn_receipts: TurnReceiptRepository | None
    persistence_outbox: PersistenceOutbox
    persistence_worker: PersistenceWorker
    topology2: Topology2Repository
    models: ModelRegistry
    embeddings: EmbeddingRegistry
    nlp_router: NlpRouter
    profiler: ProfilerService
    request_timings: RequestTimingRegistry
    conversation_segments: ConversationSegmentStore
    session_passports: SessionPassportStore
    segment_manager: ConversationSegmentManager
    query_service: GraphQueryService
    web_search: TavilySearchService | None
    agent: AgentService
    organizations: dict = field(default_factory=dict)


# Construct the application container from validated operator settings.
# Instantiate shared Redis clients, evidence stores, collectors, models, and the agent
# once for the Telegram runtime.
@dataclass(slots=True)
class OrganizationServices:
    settings: Settings
    network_discovery: NetworkDiscoveryService
    dns_resolution: DnsResolutionService
    topology2: Topology2Repository
    query_service: GraphQueryService
    infrastructure_service: InfrastructureQueryService


def _build_sources(settings: Settings, redis, owner=None, organization=None):
    checkmk_configured = (organization is None or organization.infrastructure.use_global_configuration
                          or organization.infrastructure.checkmk is not None)
    network_discovery = NetworkDiscoveryService(redis.runtime, settings.network_discovery, organization_id=owner)
    dns_resolution = DnsResolutionService(settings.dns_resolution, settings.network_discovery, ipv6=settings.ipv6)
    topology2 = build_repository(settings.checkmk, query_limits=settings.agent.topology2_query,
                                 live_enabled=(settings.agent.context_broker.collector_sources.checkmk and checkmk_configured),
                                 topology_settings=settings.topology, ipv6=settings.ipv6)
    topology2.organization = (owner, organization) if owner else None
    topology2.dns_resolver = dns_resolution
    topology2.network_discovery = network_discovery
    query_service = GraphQueryService(topology2, settings.agent.topology2_query, observations=settings.agent.observations)
    live_service = None
    if settings.agent.livestatus_query.enabled and checkmk_configured:
        live_service = LivestatusQueryService(settings.checkmk.livestatus_socket, settings.agent.livestatus_query)
    network_probe = (
        NetworkProbeService(redis.runtime, settings.topology, settings.network_discovery)
        if settings.topology.network_probe_tools_enabled else None
    )
    diagnostics = settings.topology.external_network_diagnostics
    rdap = (
        RdapService(
            redis.runtime,
            cache_prefix=settings.topology.redis_prefix,
            timeout_seconds=diagnostics.rdap_timeout_seconds,
            cache_ttl_seconds=diagnostics.rdap_cache_ttl_seconds,
            max_response_bytes=diagnostics.rdap_max_response_bytes,
            ipv6=settings.ipv6,
        )
        if diagnostics.rdap_enabled else None
    )
    infrastructure_service = InfrastructureQueryService(
        query_service, live_service, topology2,
        priority=settings.agent.context_broker.evidence_source_priority,
        enabled=lambda name: bool(
            (name == "cache" and settings.agent.context_broker.collector_sources.cache
                and collector_source_enabled("cache"))
            or (name == "checkmk" and settings.agent.context_broker.collector_sources.checkmk
                and live_service is not None and collector_source_enabled("checkmk"))
            or (name in {"ssh", "snmp_netconf"}
                and getattr(settings.agent.context_broker.collector_sources, name)
                and collector_source_enabled(name))
        ),
        standard=settings.agent.interface_standard,
        settings=settings.agent.infrastructure_query,
        declaration=settings.agent.e0_declaration,
        presentation=settings.agent.e0.presentation,
        adapters=build_collectors(settings, topology2, redis.runtime,
                                 settings.agent.infrastructure_query.collector_catalog, network_probe=network_probe),
        external_network=ExternalNetworkDiagnostics(
            diagnostics, settings.ipv6, rdap,
            network_probe if settings.agent.context_broker.collector_sources.network_probe else None,
            probe_cache_ttl_seconds=settings.topology.network_probe_cache_ttl_seconds,
        ),
    )
    return OrganizationServices(settings, network_discovery, dns_resolution, topology2, query_service, infrastructure_service)


def build_container(settings: Settings) -> Container:
    configured = getattr(settings, "organizations", {})
    source_settings = ({owner: settings.for_organization(owner) for owner in configured}
                       if configured else {None: settings})
    for directory in dict.fromkeys(Path(value.topology.juniper_netconf_private_key_file).parent
                                   for value in source_settings.values()):
        secure_private_keys(directory)
    redis = RedisClients.build(settings.redis)
    organizations = {
        owner: _build_sources(value, redis, owner, configured.get(owner))
        for owner, value in source_settings.items()
    }
    # Tool contracts are shared; only their runtime data services are scoped.
    # Wiring may inspect the common schema before there is a Telegram request.
    first = next(iter(organizations))
    with organization_scope(first):
        return _build_shared(settings, redis, organizations)


def _build_shared(settings, redis, organizations):
    def service(name):
        return (OrganizationService(organizations, name) if settings.organizations
                else getattr(organizations[None], name))
    network_discovery = service("network_discovery")
    dns_resolution = service("dns_resolution")
    topology2 = service("topology2")
    query_service = service("query_service")
    infrastructure_service = service("infrastructure_service")
    models = ModelRegistry(
        settings.llm.connections,
        settings.llm.models,
        settings.llm.defaults,
        settings.logging.llm,
    )
    embeddings = EmbeddingRegistry(
        settings.llm.connections,
        settings.llm.models,
        settings.llm.embeddings,
    )
    nlp_router = NlpRouter(
        settings.agent.nlp_routing,
        slot_validators={
            "asset_ref": topology2.is_known_host_reference,
        },
        asset_reference_resolver=topology2.find_host_references,
    )
    turn_receipts = (
        TurnReceiptRepository(
            redis.sessions,
            ttl_seconds=settings.feedback.turn_receipt.ttl_seconds,
            max_evidence_records=(settings.feedback.turn_receipt.max_evidence_records),
        )
        if settings.feedback.turn_receipt.enabled
        else None
    )
    sessions = SessionRepository(
        redis.sessions,
        ttl_seconds=settings.redis.session_ttl_seconds,
        lifecycle=settings.session_lifecycle,
        turn_receipts=turn_receipts,
    )
    persistence_outbox = PersistenceOutbox(
        redis.sessions,
        done_ttl_seconds=settings.agent.persistence.done_ttl_seconds,
    )
    conversation_segments = ConversationSegmentStore(
        redis.vectors,
        embeddings,
        settings.agent.conversation_segments,
        canonical_redis=redis.sessions,
        sessions=sessions,
    )
    session_passports = SessionPassportStore(
        redis.vectors,
        embeddings,
        settings.agent.conversation_segments,
        canonical_redis=redis.sessions,
    )
    segment_manager = ConversationSegmentManager(
        sessions=sessions,
        store=conversation_segments,
        summarizer=SegmentSummarizer(models, settings.agent.conversation_segments),
        settings=settings.agent.conversation_segments,
        lifecycle=settings.session_lifecycle,
        session_passport_store=session_passports,
        outbox=(persistence_outbox if settings.agent.persistence.enabled else None),
        topology=topology2,
    )
    persistence_worker = PersistenceWorker(
        persistence_outbox,
        {
            "segment_archive": scoped_job(settings, segment_manager.process_segment_archive),
            "segment_extract": scoped_job(settings, segment_manager.process_segment_extract),
            "session_finalize": scoped_job(settings, segment_manager.process_session_finalize),
            "passport_index": segment_manager.process_passport_index,
        },
        batch_size=settings.agent.persistence.batch_size,
        reclaim_idle_seconds=settings.agent.persistence.reclaim_idle_seconds,
        max_attempts=settings.agent.persistence.max_attempts,
    )
    tools = []
    tools.extend(build_conversation_segment_tools(
        conversation_segments, sessions, session_passports,
        settings.agent.conversation_segments, topology2))
    web_search = TavilySearchService(settings.web_search) if settings.web_search.enabled else None
    if web_search is not None:
        tools.extend(register_web_tools(web_search, tool_logging=settings.logging.tools,
                      tool_result_encoding=settings.agent.tool_result_encoding,
                      tool_cache=settings.agent.tool_cache,
                      standard=settings.agent.interface_standard,
                      declaration=settings.agent.e0_declaration))
    tools.append(register_infrastructure_tool(
        infrastructure_service, tool_logging=settings.logging.tools,
        include_catalogue=not settings.agent.reference_context.enabled,
        tool_cache=settings.agent.tool_cache,
        tool_result_encoding=settings.agent.tool_result_encoding,
        standard=settings.agent.interface_standard,
        declaration=settings.agent.e0_declaration))
    if any(bundle.settings.dns_resolution.enabled for bundle in organizations.values()):
        tools.append(register_dns_tool(dns_resolution, query_service,
            tool_logging=settings.logging.tools, standard=settings.agent.interface_standard,
            declaration=settings.agent.e0_declaration))
    profiler = ProfilerService(
        enabled=settings.profiling.enabled,
        output_dir=settings.profiling.output_dir,
        default_clock=settings.profiling.default_clock,
        default_top=settings.profiling.default_top,
        formats=settings.telegram.message_formats,
    )
    request_timings = RequestTimingRegistry()
    checkpointer = build_conversation_checkpointer(
        redis.checkpoints, settings.agent.conversation_segments
    )
    agent = AgentService(
        image_settings=settings.telegram.images,
        settings=settings.agent,
        models=models,
        sessions=sessions,
        tools=tools,
        topology2=topology2,
        query_service=query_service,
        infrastructure_service=infrastructure_service,
        request_timings=request_timings,
        segment_manager=segment_manager,
        persistence_outbox=(
            persistence_outbox if settings.agent.persistence.enabled else None
        ),
        nlp_router=nlp_router,
        checkpointer=checkpointer,
        organization_settings=settings,
    )
    return Container(
        settings=settings,
        network_discovery=network_discovery,
        dns_resolution=dns_resolution,
        redis=redis,
        sessions=sessions,
        turn_receipts=turn_receipts,
        persistence_outbox=persistence_outbox,
        persistence_worker=persistence_worker,
        topology2=topology2,
        models=models,
        embeddings=embeddings,
        nlp_router=nlp_router,
        profiler=profiler,
        request_timings=request_timings,
        conversation_segments=conversation_segments,
        session_passports=session_passports,
        segment_manager=segment_manager,
        query_service=query_service,
        web_search=web_search,
        agent=agent,
        organizations=organizations,
    )
