# Construct the runtime dependency graph from validated settings.
# This module wires stores, collectors, model clients, the agent, and the Telegram
# adapter; it should not own request-specific evidence.

from __future__ import annotations

import os
from dataclasses import dataclass

from nerdush.agent import AgentService
from nerdush.agent.segment_tools import build_conversation_segment_tools
from nerdush.agent.tools import build_agent_tools
from nerdush.agent.understanding_cache import UnderstandingSemanticCache
from nerdush.checkmk import LivestatusClient, TopologyService
from nerdush.config import Settings
from nerdush.discovery.linux_proc_tools import LinuxProcService
from nerdush.discovery.netconf_tools import JuniperNetconfService
from nerdush.discovery.network_probe_tools import NetworkProbeService
from nerdush.discovery.pfsense_config import PfSenseConfigService
from nerdush.discovery.snmp_tools import SnmpInterfaceService
from nerdush.hitl import ActionGateway, RedisActionStore
from nerdush.memory import (
    ConversationSegmentManager,
    ConversationSegmentStore,
    IncidentMemory,
    InvestigationWorkspaceRepository,
    L2ProfileStore,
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
from nerdush.network import NetworkDiscoveryService
from nerdush.observability import ProfilerService, RequestTimingRegistry
from nerdush.routing import NlpRouter
from nerdush.semantic_catalog import SemanticFieldCatalog
from nerdush.topology import TopologyRepository
from nerdush.topology2.repository import Topology2Repository, build_repository
from nerdush.websearch import TavilySearchService


@dataclass(slots=True)
class Container:
    settings: Settings
    redis: RedisClients
    sessions: SessionRepository
    turn_receipts: TurnReceiptRepository | None
    incidents: IncidentMemory
    investigation_workspaces: InvestigationWorkspaceRepository
    understanding_cache: UnderstandingSemanticCache
    semantic_catalog: SemanticFieldCatalog
    persistence_outbox: PersistenceOutbox
    persistence_worker: PersistenceWorker
    l2_profiles: L2ProfileStore
    topology: TopologyService
    network_discovery: NetworkDiscoveryService
    topology_repository: TopologyRepository
    topology2: Topology2Repository
    juniper_netconf: JuniperNetconfService | None
    snmp_interfaces: SnmpInterfaceService | None
    linux_proc: LinuxProcService | None
    network_probes: NetworkProbeService | None
    pfsense_config: PfSenseConfigService | None
    models: ModelRegistry
    embeddings: EmbeddingRegistry
    nlp_router: NlpRouter
    profiler: ProfilerService
    request_timings: RequestTimingRegistry
    conversation_segments: ConversationSegmentStore
    session_passports: SessionPassportStore
    segment_manager: ConversationSegmentManager
    hitl: ActionGateway
    agent: AgentService


# Construct the application container from validated operator settings.
# Instantiate shared Redis clients, evidence stores, collectors, models, and the agent
# once for the Telegram runtime.
def build_container(settings: Settings) -> Container:
    redis = RedisClients.build(settings.redis)
    semantic_catalog = SemanticFieldCatalog.load(
        settings.agent.context_broker.semantic_catalog.file
    )
    topology_repository = TopologyRepository(redis.runtime, settings.topology)
    topology2 = build_repository(settings.checkmk)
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
    understanding_cache = UnderstandingSemanticCache(
        redis.vectors,
        embeddings,
        settings.agent.context_broker.semantic_cache,
        semantic_catalog_hash=semantic_catalog.sha256,
    )
    nlp_router = NlpRouter(
        settings.agent.nlp_routing,
        slot_validators={
            "asset_ref": topology_repository.is_known_host_reference,
        },
        asset_reference_resolver=topology_repository.find_host_references,
    )
    turn_receipts = (
        TurnReceiptRepository(
            redis.sessions,
            ttl_seconds=settings.feedback.turn_receipt.ttl_seconds,
            max_evidence_records=(
                settings.feedback.turn_receipt.max_evidence_records
            ),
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
    incidents = IncidentMemory(redis.memory, redis.vectors, embeddings)
    investigation_workspaces = InvestigationWorkspaceRepository(
        redis.memory,
        ttl_seconds=settings.agent.context_broker.workspace_ttl_seconds,
    )
    persistence_outbox = PersistenceOutbox(
        redis.sessions,
        done_ttl_seconds=settings.agent.persistence.done_ttl_seconds,
    )
    l2_profiles = L2ProfileStore(redis.sessions, sessions)
    conversation_segments = ConversationSegmentStore(
        redis.vectors,
        embeddings,
        settings.agent.conversation_segments,
    )
    session_passports = SessionPassportStore(
        redis.vectors,
        embeddings,
        settings.agent.conversation_segments,
    )
    segment_manager = ConversationSegmentManager(
        sessions=sessions,
        store=conversation_segments,
        summarizer=SegmentSummarizer(models, settings.agent.conversation_segments),
        settings=settings.agent.conversation_segments,
        lifecycle=settings.session_lifecycle,
        session_passport_store=session_passports,
        outbox=(persistence_outbox if settings.agent.persistence.enabled else None),
    )
    persistence_worker = PersistenceWorker(
        persistence_outbox,
        {
            "segment_archive": segment_manager.process_segment_archive,
            "l2_profile_update": l2_profiles.process_update_job,
        },
        batch_size=settings.agent.persistence.batch_size,
        reclaim_idle_seconds=settings.agent.persistence.reclaim_idle_seconds,
        max_attempts=settings.agent.persistence.max_attempts,
    )
    topology = TopologyService(
        LivestatusClient(
            settings.checkmk.livestatus_socket,
            timeout_seconds=settings.checkmk.query_timeout_seconds,
            max_concurrent_queries=settings.checkmk.max_concurrent_queries,
        )
    )
    network_discovery = NetworkDiscoveryService(
        redis.runtime, settings.network_discovery
    )
    juniper_netconf = (
        JuniperNetconfService(redis.runtime, settings.topology)
        if settings.topology.juniper_netconf_enabled
        and settings.topology.juniper_netconf_tools_enabled
        else None
    )
    snmp_interfaces = (
        SnmpInterfaceService(settings.topology)
        if settings.topology.snmp_probe_enabled and settings.topology.snmp_tools_enabled
        else None
    )
    linux_proc = (
        LinuxProcService(redis.runtime, settings.topology)
        if settings.topology.linux_proc_tools_enabled
        else None
    )
    network_probes = (
        NetworkProbeService(
            redis.runtime, settings.topology, settings.network_discovery
        )
        if settings.topology.network_probe_tools_enabled
        else None
    )
    pfsense_config = (
        PfSenseConfigService(redis.runtime, settings.topology)
        if settings.topology.pfsense_config_enabled
        and settings.topology.pfsense_config_tools_enabled
        else None
    )
    web_search = (
        TavilySearchService(settings.web_search)
        if settings.web_search.enabled and os.environ.get("TAVILY_API_KEY", "").strip()
        else None
    )
    tools = build_agent_tools(
        topology,
        incidents,
        models,
        enable_model_consultation=settings.agent.enable_model_consultation,
        topology2=topology2,
        topology2_query=settings.agent.topology2_query,
        network_discovery=network_discovery,
        topology_repository=topology_repository,
        juniper_netconf=juniper_netconf,
        snmp_interfaces=snmp_interfaces,
        linux_proc=linux_proc,
        network_probes=network_probes,
        pfsense_config=pfsense_config,
        web_search=web_search,
        nlp_router=nlp_router,
        tool_logging=settings.logging.tools,
        tool_result_encoding=settings.agent.tool_result_encoding,
        tool_cache=settings.agent.tool_cache,
        delegation=settings.agent.delegation,
        evidence_source_priority=settings.agent.context_broker.evidence_source_priority,
    )
    tools.extend(build_conversation_segment_tools(conversation_segments))
    profiler = ProfilerService(
        enabled=settings.profiling.enabled,
        output_dir=settings.profiling.output_dir,
        default_clock=settings.profiling.default_clock,
        default_top=settings.profiling.default_top,
    )
    request_timings = RequestTimingRegistry()
    checkpointer = build_conversation_checkpointer(
        redis.checkpoints, settings.agent.conversation_segments
    )
    hitl = ActionGateway(
        settings=settings.agent.hitl,
        store=RedisActionStore(
            redis.runtime,
            audit_ttl_seconds=settings.agent.hitl.audit_ttl_seconds,
        ),
        checkpointer=checkpointer,
    )
    agent = AgentService(
        settings=settings.agent,
        models=models,
        sessions=sessions,
        tools=tools,
        understanding_cache=understanding_cache,
        request_timings=request_timings,
        segment_manager=segment_manager,
        persistence_outbox=(
            persistence_outbox if settings.agent.persistence.enabled else None
        ),
        nlp_router=nlp_router,
        investigation_workspaces=investigation_workspaces,
        topology_repository=topology_repository,
        semantic_catalog=semantic_catalog,
        checkpointer=checkpointer,
    )
    return Container(
        settings=settings,
        redis=redis,
        sessions=sessions,
        turn_receipts=turn_receipts,
        incidents=incidents,
        investigation_workspaces=investigation_workspaces,
        understanding_cache=understanding_cache,
        semantic_catalog=semantic_catalog,
        persistence_outbox=persistence_outbox,
        persistence_worker=persistence_worker,
        l2_profiles=l2_profiles,
        topology=topology,
        network_discovery=network_discovery,
        topology_repository=topology_repository,
        topology2=topology2,
        juniper_netconf=juniper_netconf,
        snmp_interfaces=snmp_interfaces,
        linux_proc=linux_proc,
        network_probes=network_probes,
        pfsense_config=pfsense_config,
        models=models,
        embeddings=embeddings,
        nlp_router=nlp_router,
        profiler=profiler,
        request_timings=request_timings,
        conversation_segments=conversation_segments,
        session_passports=session_passports,
        segment_manager=segment_manager,
        hitl=hitl,
        agent=agent,
    )
