from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Literal

from nerdush.checkmk import TopologyService
from nerdush.config import (
    DelegationSettings,
    ToolCacheSettings,
    ToolLoggingSettings,
    ToolResultEncoding,
    Topology2QuerySettings,
)
from nerdush.discovery.linux_proc_tools import LinuxProcService
from nerdush.discovery.netconf_tools import JuniperNetconfService
from nerdush.discovery.network_probe_tools import NetworkProbeService
from nerdush.discovery.pfsense_config import PfSenseConfigService
from nerdush.discovery.snmp_tools import SnmpInterfaceService
from nerdush.memory import IncidentMemory
from nerdush.models import ModelRegistry
from nerdush.network import NetworkDiscoveryService
from nerdush.topology import TopologyRepository
from nerdush.topology2.repository import Topology2Repository
from nerdush.websearch import (
    TavilySearchService,
)

from .checkmk_tools import register_checkmk_tools
from .evidence_reading_tool import register_evidence_reading_tools
from .host_locator import resolve_host_locator
from .infrastructure_inspection_tool import register_infrastructure_inspection_tools
from .infrastructure_query_tool import register_infrastructure_query_tools
from .junos_tools import register_junos_tools
from .linux_tools import register_linux_tools
from .model_consultation_tool import register_model_consultation_tools
from .network_diagnostics_tool import register_network_diagnostics_tools
from .network_discovery_tools import register_network_discovery_tools
from .network_probe_tool import register_network_probe_tools
from .operational_knowledge_tool import register_operational_knowledge_tools
from .pfsense_tools import register_pfsense_tools
from .snmp_tools import register_snmp_tools
from .tool_execution import (
    _content_text,  # noqa: F401 -- re-exported for agent/service.py
)
from .tool_execution import (
    execute_tool as _execute_tool,  # noqa: F401 -- re-exported; tests patch agent_tools._execute_tool directly
)
from .topology2_tool import register_topology2_tools
from .topology_exploration_tool import register_topology_exploration_tools
from .topology_tools import register_topology_tools
from .web_search_tool import register_web_search_tools

if TYPE_CHECKING:
    from nerdush.routing.nlp_router import NlpRouter


logger = logging.getLogger(__name__)

# Source adapters are retained for deterministic runtime evidence, caching and
# provenance. They are deliberately excluded from the model-visible tool catalog.
INTERNAL_RUNTIME_TOOL_NAMES = frozenset(
    {
        "get_monitoring_summary",
        "get_critical_services",
        "get_problem_hosts",
        "get_problem_services",
        "get_recent_state_changes",
        "get_downtime_problems",
        "find_monitored_objects",
        "get_group_problems",
        "get_host_context",
        "get_service_context",
        "search_confirmed_incidents",
        "discover_network_hosts",
        "resolve_host_identity",
        "get_topology_asset",
        "search_topology_assets",
        "get_topology_subgraph",
        "get_topology_blast_radius",
        "get_unaccounted_hosts",
        "get_topology_changes",
        "get_host_details",
        "list_hardware_inventory",
        "get_hardware_inventory",
        "query_hardware_inventory",
        "search_infrastructure_inventory",
        "get_network_inventory",
        "get_junos_system",
        "get_junos_chassis",
        "get_snmp_inventory",
        "get_snmp_interfaces",
        "get_snmp_standard",
        "get_snmp_subtree",
        "get_junos_interfaces",
        "get_junos_diagnostics",
        "get_junos_committed_config",
        "get_linux_system",
        "get_linux_hardware",
        "get_linux_interfaces",
        "get_linux_storage",
        "get_linux_zfs",
        "get_linux_diagnostics",
        "search_linux_log_anomalies",
        "get_pfsense_config",
        "run_network_probe",
    }
)




# Build agent tools.
def build_agent_tools(
    topology: TopologyService,
    incidents: IncidentMemory,
    models: ModelRegistry,
    *,
    enable_model_consultation: bool,
    topology2: Topology2Repository | None = None,
    topology2_query: Topology2QuerySettings | None = None,
    network_discovery: NetworkDiscoveryService | None = None,
    topology_repository: TopologyRepository | None = None,
    juniper_netconf: JuniperNetconfService | None = None,
    snmp_interfaces: SnmpInterfaceService | None = None,
    linux_proc: LinuxProcService | None = None,
    network_probes: NetworkProbeService | None = None,
    pfsense_config: PfSenseConfigService | None = None,
    web_search: TavilySearchService | None = None,
    nlp_router: NlpRouter | None = None,
    tool_logging: ToolLoggingSettings | None = None,
    tool_result_encoding: ToolResultEncoding = "compact",
    tool_cache: ToolCacheSettings | None = None,
    delegation: DelegationSettings | None = None,
    evidence_source_priority: Sequence[str] = ("redis", "checkmk", "snmp_netconf", "ssh"),
) -> list:
    tool_logging = tool_logging or ToolLoggingSettings()
    tool_cache = tool_cache or ToolCacheSettings()

    async def _host_locator(
        host: str, *, backend: Literal["checkmk", "inventory"]
    ) -> tuple[str, str, dict[str, str] | None]:
        """Resolve every non-empty host input to a canonical backend locator.

        Thin wrapper: the real logic lives in host_locator.py now, so it can
        be imported and tested standalone. Kept here as a same-signature
        closure over topology_repository so none of this file's nine call
        sites needed to change.
        """

        return await resolve_host_locator(topology_repository, host, backend=backend)


    checkmk_tools = register_checkmk_tools(
        topology,
        incidents,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
        tool_cache=tool_cache,
        topology_repository=topology_repository,
    )

    network_discovery_tools = (
        register_network_discovery_tools(
            network_discovery,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
        )
        if network_discovery is not None
        else []
    )

    topology_tools = (
        register_topology_tools(
            topology_repository,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
        )
        if topology_repository is not None
        else []
    )

    junos_tools = (
        register_junos_tools(
            juniper_netconf,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
            tool_cache=tool_cache,
            topology_repository=topology_repository,
            snmp_interfaces=snmp_interfaces,
        )
        if juniper_netconf is not None
        else []
    )

    linux_tools = (
        register_linux_tools(
            linux_proc,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
            tool_cache=tool_cache,
            topology_repository=topology_repository,
        )
        if linux_proc is not None
        else []
    )

    pfsense_tools = (
        register_pfsense_tools(
            pfsense_config,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
            tool_cache=tool_cache,
            topology_repository=topology_repository,
        )
        if pfsense_config is not None
        else []
    )

    network_probe_tools = (
        register_network_probe_tools(
            network_probes,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
            tool_cache=tool_cache,
        )
        if network_probes is not None
        else []
    )

    result = list(checkmk_tools)
    result.extend(network_discovery_tools)
    result.extend(topology_tools)
    result.extend(junos_tools)
    if snmp_interfaces is not None:
        result.extend(register_snmp_tools(
            snmp_interfaces,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
            tool_cache=tool_cache,
            topology_repository=topology_repository,
        ))
    result.extend(linux_tools)
    result.extend(pfsense_tools)
    result.extend(network_probe_tools)

    model_consultation_tools = register_model_consultation_tools(
        models,
        enable_model_consultation=enable_model_consultation,
        delegation=delegation,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
    )
    result.extend(model_consultation_tools)

    internal_tools = {item.name: item for item in result}

    infrastructure_inspection_tools = register_infrastructure_inspection_tools(
        internal_tools,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
        tool_cache=tool_cache,
        topology_repository=topology_repository,
        linux_proc=linux_proc,
        evidence_source_priority=evidence_source_priority,
    )

    infrastructure_query_tools = register_infrastructure_query_tools(
        topology,
        internal_tools,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
    )

    topology_exploration_tools = register_topology_exploration_tools(
        internal_tools,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
    )
    network_diagnostics_tools = register_network_diagnostics_tools(
        internal_tools,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
        tool_cache=tool_cache,
    )
    web_search_tools = register_web_search_tools(
        web_search,
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
        tool_cache=tool_cache,
    )
    evidence_reading_tools = register_evidence_reading_tools(
        tool_logging=tool_logging,
        tool_result_encoding=tool_result_encoding,
    )

    result.extend(infrastructure_inspection_tools)
    result.extend(infrastructure_query_tools)
    result.extend(topology_exploration_tools)
    result.extend(network_diagnostics_tools)
    result.extend(evidence_reading_tools)
    result.extend(web_search_tools)
    result.extend(
        register_operational_knowledge_tools(
            internal_tools,
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
        )
    )
    if topology2 is not None:
        result.extend(register_topology2_tools(
            topology2,
            limits=topology2_query or Topology2QuerySettings(),
            tool_logging=tool_logging,
            tool_result_encoding=tool_result_encoding,
        ))
    return result
